# Tacit visual overhaul

The app grew 22 themes, five keyframes and a few hundred lines of motion by
accumulation. Each addition was defensible on its own day; together they read as a
kit rather than a house style, and some of it is measurably sloppy: raw durations
next to tokenised ones, `×` and `✕` typed as characters where every other control
draws an SVG path, focus and selection states that differ per surface.

This plan takes the surface apart and puts it back as one system. Three worlds
survive as anchors, twenty themes are authored rather than generated, motion gets a
contract instead of a mood, and every control gets read the way a person reads it:
for what it does, in the language the product already uses.

Two rules govern every phase, and they are the ones the work is measured against:

- **Impeccable** (the design skill): the craft floor is the entry price. Contrast,
  depth with a real offset, spacing rhythm, type measure, one authored motion
  moment, every state present, browser surfaces styled, copy that names its action.
  Nested cards, gradient text, a kicker above a heading, a bar down one side of a
  rounded box, gray text on a colored surface, system display faces, emoji or Unicode
  glyphs standing in for icons: refused.
- **AntiSlop** (the writing skill): applies to every string the user reads. No
  banned vocabulary, no "seamless", no rule of three, uneven sentence lengths,
  active voice, controls named by their action, errors naming the problem and the
  recovery.

Nothing here ships on code review alone. Each phase ends with rendered evidence at
1440, 1024 and 390 px, keyboard and touch, across the surfaces named in Phase 1.

## House rules this plan inherits

From CONTRIBUTING.md, unchanged and still binding:

- `python -m unittest discover -s tests -t .` stays green except the seven failures
  that predate this work (3 in `test_evidence`, 2 in `test_mechanism_switches`,
  2 in `TestCommitIdentity`).
- `site/assets/app.css` is a byte copy of `static/style.css`. Re-copy it in the same
  commit as any stylesheet change, or `test_demo_shell` fails.
- The frontend weight budgets are measured, not assumed. Raise them with a note in
  the same commit, never silently.
- `scripts/check_prose.py --all` gates the new UI strings. Banned patterns fail the
  run; judgment patterns warn, and the warning count does not grow.
- `plan.md` is a work file. It is committed, but it is not documentation, so it does
  not carry `path:line` citations. Anything that becomes a published claim goes into
  `site/md/` with the line that proves it.
- Version: each phase that changes what a person sees bumps the patch; the set of
  phases that ships a new theme system bumps the minor.

---

## Phase 1 - Measure the surface before touching it

Goal: a written record of what is there, so "modern" means something checkable and
the overhaul can be judged against a number rather than a feeling.

Do:

- Render every one of the 22 current themes at 1440 / 1024 / 390 px across the
  surfaces a person actually uses: transcript, composer, settings overlay (all tabs),
  terminal, delegation panel, brain, git, trash, prompts.
- Compute, per theme: body/secondary/placeholder contrast against ground and against
  raised surfaces; accent-on-ground; focus ring visibility against both.
  `tests/test_style_themes.py` already has the ratio maths; extend it to report, not
  only to assert.
- Inventory the slop: raw `transition`/`animation` durations outside `--dur-*`
  (8 today), `@keyframes` and what each is for (5 today), Unicode glyph controls
  (`×` in app.js, git.js twice, harness.js, platform.js four times; `✕` in
  index.html; `→` in delegation.js), duplicated control idioms, and any place a
  browser default still shows through (`::selection`, caret, scrollbar, focus ring).
- Record weight per page and per file, raw and gzipped, against the budgets.

Deliverable: a findings list appended to this file under `## Findings`, with the
count each number had at measurement. No product change in this phase.

Acceptance:

- Every theme has a recorded contrast table, and the failures are named.
- The glyph, duration and keyframe inventories are complete enough that Phase 6 and
  Phase 8 can be finished by checking them off.

## Phase 2 - Cut the theme set to three anchors - DONE (2.34.1)

Four blocks remain: graphite, nocturne, and the gold-leaf pair. The AAA pair went too,
on instruction, and its ids are carried like any other - `contrast` to the darkest
survivor (`kinpaku-dark`), `contrast-light` to the only surviving light world
(`kinpaku`) - because a preference that promised a ratio is answered here by the
nearest ground, which is the honest mapping and not a promise kept.

What that removed is a test, not just a palette: `AAA_THEMES` and the 7:1 bar went with
it, so nothing in the suite now measures an accessibility instrument. Phase 5 owns that
gap and has to close it on purpose rather than inherit it.

Also landed here: `THEME_CARRIED` now names all sixteen deleted ids plus the four the
appearance revamp retired, each mapped by tone first and then ground lightness, so
nobody's stored preference falls through to a dark default; the two legacy entries that
pointed at deleted worlds (`vapor`, `ember`) were re-pointed. `site/assets/demo.js`
carries its ground colours from the stylesheet rather than a remembered copy, which
corrected two stale values. `scripts/build_site.py` gained the README's other two
languages as pages, because the trilingual README linked to pages the build never wrote
and the build was exiting 1; the translations render from the root file instead of
joining `site/md/`, so the docs set's reachability rule is untouched.

### Original spec for phase 2

Goal: one deletion that leaves the product with the three worlds worth keeping, and
no one's saved preference stranded.

Keep: `graphite` (the default, warm graphite with a petrol accent), `nocturne`
(indigo-slate with one brass lamp), and the gold-leaf pair `kinpaku` / `kinpaku-dark`
as a single world with two readings.

Do:

- Delete the other 18 `[data-theme]` blocks from `static/style.css`, their `THEMES`
  entries in `static/app.js`, and their `.sw-<id>` swatch rules.
- Extend `THEME_CARRIED` so every removed id resolves to the nearest surviving theme
  by tone and lightness. A person who picked a light theme must not be moved onto a
  dark one by an upgrade they did not ask for; a preference for a world that no
  longer exists is a preference to carry, not an invalid value.
- `resolveTheme` keeps its current shape: unknown id, nearest survivor, never the
  default.

Acceptance:

- `tests/test_style_themes.py` passes with `THEME_COUNT = 4`, and a new test asserts
  every removed id appears in `THEME_CARRIED`.
- No theme block, registry entry or swatch rule survives without the other two
  (the existing three-way agreement test covers this; it must still pass).
- The Appearance panel renders three cards, grouped as they are today.

## Phase 3 - Write the design system down - DONE

The specification ships as `site/md/design.md`, not as a root `DESIGN.md`. The repo
already ignores `DESIGN.md` in `.gitignore` (lines 14 and 33, "design notes … are working
copies, not shipped"), so writing the file there and force-adding it would have
overridden a decision the repository had already made. The docs page is the opposite
call: it is shipped, reachable from `site/md/index.md`, gated by the citation and link
tests, and covered by the prose denylist because `site/md/` already is.

It states the mode, the token contract (28 tokens, compared against the default's set),
the contrast floors with the numbers each surviving theme actually measures, the ground /
surface / float band, naming, the motion scale and its rules, icons, browser surfaces,
layout, copy and the refusals. Where a rule has no check yet it is marked **open** with
its measured count rather than written as an ideal: `--fadetext` at 3.77-4.11 with no
floor, no AAA instrument, 22 raw durations across 11 lines, three `width` transitions,
nine glyph controls, one stray selection override, a duplicated `outline: none`, WebKit-only
scrollbars, and the 540px main floor overflowing a 390px viewport.

`CONTRIBUTING.md` points at the page and records that the root file is ignored on purpose.
No version bump: this phase changed documentation, not what a person sees in the app.

### Phase 3 - Write the design system down (brief as written before the work)

Goal: a `DESIGN.md` at the repo root that states the decisions, so the next
contribution argues with a document instead of with a taste.

Contents, each with the reason and the number that backs it:

- Modes. Tacit is **Operate** with a **Read** surface inside it (the transcript).
  Ambition shows as precision here, not as spectacle.
- The three anchor worlds: what each is made of, what it is for, and where it came
  from (graphite for long sessions in a lit room, nocturne for the same at night,
  kinpaku for someone who wants the tool to look like an object).
- The token contract: the names every theme must define, the rgb companions, and the
  rule that a theme paints surfaces and never touches the scale.
- Motion contract: which transitions exist, what each duration is for, the single
  authored moment, and the reduced-motion behaviour.
- Naming: material and light, never mood adjectives. A hint must let someone choose
  without hovering.
- Contrast floors and how they are verified.
- The ban list applied to this app, with the local example that triggered it.

Acceptance:

- The specification is a shipped docs page, and every rule in it is either a token name, a
  number, or a `path:line` the citation test resolves.
- No claim in it that the tests cannot check.

## Phase 4 - Author ten dark themes - DONE (2.34.3)

Ten dark worlds ship: graphite, nocturne and kinpaku dark as the anchors, plus basalt,
umber, moss, pewter, damson, olive and concrete. Names are materials, hints name ground
and accent, and every one declares the same 28 tokens with `color-scheme: dark`, rgb
companions derived from their own hex, and no scale token touched.

The plan's acceptance line said `THEME_COUNT = 12`; the real number is **11**, because
the AAA removal in Phase 2 left one surviving light world rather than two. Recorded here
rather than corrected silently, since the document is what the next phase reads.

Also closed in this phase, from the Phase 1 findings: `--fadetext` had no floor and every
world failed it (3.77 to 4.11). It now has a 4.5:1 guard in the existing contrast loop,
and all eleven grounds derive their quiet tier from their own hue instead of borrowing one
grey. Measured after the change: 4.63 to 4.84. Verified in a browser render, not only in
the parser.

New guard: no two grounds sit closer than 4.0 in CIE76. The bar is set by the closest pair
already shipping (graphite and kinpaku-dark at 4.3), so it stops a new theme from being a
rounding error on its neighbour without retroactively condemning the anchors.

### Phase 4 - Author ten dark themes (brief as written before the work)

Goal: ten dark worlds that are distinguishable at a glance and identical in
behaviour, built from the token contract rather than around it.

Rules:

- Names from material and light: `graphite`, `nocturne`, `kinpaku dark`, plus seven
  more. No "midnight", no "cyber", no adjective that could describe any of them.
- Each hint names the ground and the accent in terms a person can picture, and each
  differs from its neighbours in more than the last digit of a hex value.
- Full token set per theme, `color-scheme` matching the ground, rgb companions
  derived from their hex, and no scale token redefined anywhere.
- Contrast floors met in every state, including disabled and selected, verified by
  the test rather than by eye.
- Semantic colours (success, warning, error) stay legible on the theme's own ground
  and keep a non-colour cue where they carry meaning.

Acceptance:

- `THEME_COUNT = 12` at this point: ten dark (the four survivors plus six authored)
  and the two surviving light themes, with all existing theme tests green.
- A new test asserts no two themes share a ground within a perceptual distance
  threshold, so a theme that is a rounding error on another cannot be added quietly.
- The Appearance panel's dark group holds ten cards, and each renders correctly at
  390 px.

## Phase 5 - Author ten light themes - DONE (2.35.0)

Ten light worlds ship: kinpaku as the surviving paper, plus chalk, porcelain, spruce,
calico, newsprint, steel, kraft, stone and madder. Grounds were placed by CIE76 distance
(closest pair 5.2, bar 4.0) and each accent is derived to clear 4.5:1 as text on its own
ground, which is the light-side rule the dark set does not carry.

The accessibility instrument came back, authored rather than revived: `chalk` in the light
set and `graphite` in the dark set, both held to 7:1 on text, secondary, the quiet tier and
bubble text by a new test. graphite is the default, so the instrument is what a person gets
without ever opening Settings. Measured in a browser: graphite's quiet tier went 3.77 to
7.38, chalk's is 7.43.

Two of the plan's rules turned out to be stale rather than mine to invent. The phase text
says "vellum, signal, kinpaku survive"; Phase 2 had already deleted vellum and signal, so
nine light worlds were authored, not seven. And `THEME_CARRIED` in app.js is a live list of
retired ids that the theme test refuses to let a new world reuse: `celadon` and `jade` were
both taken, which is how `spruce` got its name. A global find-and-rename across app.js is
how the carried `celadon` entry got clobbered and then restored; the test caught it.

### Phase 5 - Author ten light themes (brief as written before the work)

Goal: the same discipline on the other side of the sun, and the accessibility
instrument back on purpose.

Rules:

- `vellum`, `signal`, `kinpaku` survive; the rest are authored, not regenerated from
  the dark values. A light theme is not an inverted dark theme: the accent has to be
  dark enough to hold 4.5:1 as text, and the raised surface has to separate from the
  ground without a border.
- One theme in each set is an accessibility instrument clearing 7:1 on text, muted,
  faded and bubble text, and its test comes back with it: Phase 2 deleted the old AAA
  pair along with the decorative set, so until this phase lands the suite measures no
  AAA instrument at all. That is the gap this phase closes, not an extra feature.
- Paper grounds carry a warm neutral ramp; screen grounds carry a cool one. Mixing
  them inside one theme is the mistake that makes a light theme look dirty.

Acceptance:

- `THEME_COUNT = 20`, ten per tone, all theme tests green, including the AAA bar this
  phase reintroduces.
- Every light theme passes 4.5:1 for body, secondary and placeholder text against
  both the ground and the raised surface.
- The high-contrast pair still clears AAA in both directions.

## Phase 6 - Motion contract - DONE (2.35.1)

The 22 raw durations and curves are zero. `--dur-*`/`--ease-*` are the only timing
vocabulary in `transition` and `animation` declarations, guarded by
`tests/test_motion_contract.py` (12 tests, 13 plants caught: a raw `.3s`, a bare `ease-in`,
an undeclared `var(--dur-9)`, a width transition with no `contain`, a stagger typed in
milliseconds, an answer that fades, a blanket rewritten as `animation: none`, a rail moved
back to width, and the closing beat taken off its reduced-motion gate).

Three cadence tokens joined the scale rather than being smuggled into `--dur-*`: a duration
is how long a change takes, a cadence is how often a status repeats, and the four pulses in
the sheet (session dot, delegation dot, compaction meter, ask hint) now share two values
instead of four.

The authored moment is now a sequence: the fold opens on a bounded `grid-template-rows`
track over `--dur-3`, calls rise into it staggered by `--cad-stagger` capped at three, the
container settles while the work runs, then the collapse lands and the answer rises one
`--dur-2` later. It is transitions, not a queue, so it interrupts by construction. Verified
in headless Chromium by seeking the real transition: at half the collapse the box measures
5px of 163, `answer-land` carries a 150ms delay and moves 6px to 0, `visibility` ends
hidden, and the shell's width never moves. Under `--force-prefers-reduced-motion` the same
toggle reports duration .01ms, delay 0, content hidden, disclosure intact.

The token meter and the tool rail are `scaleX` on a unitless custom property; the two shell
columns keep a width transition and are the only ones, each declaring `contain: layout
inline-size` so the exception is a claim the test can check.

Not done here, deferred to Phase 7 where it belongs: the full hover/active/focus-visible/
disabled audit per control. What this phase took from that acceptance line is the part that
is a theme property, and it is tested: both accents clear 3:1 on all 20 grounds, so the
palette-drawn focus ring is visible in every world.

### Phase 6 - Motion contract (brief as written before the work)

Goal: motion that reads as one author, with a single moment that belongs to Tacit.

Do:

- Replace every raw duration and curve with `--dur-*` / `--ease-*`. The eight
  offenders found in Phase 1 go to zero, and a test counts them so they stay there.
- Give the scale a job per step: 90ms press feedback, 150ms colour and border,
  220ms a card or panel changing shape, 320ms an overlay arriving. Nothing that
  announces itself twice.
- One authored moment. The candidate that fits the product: a turn's work opening as
  a card, staying open while it runs, and closing under the answer when it finishes.
  That is already the behaviour; it is currently unchoreographed. Compose it as one
  sequence with a deliberate rhythm, and make it interruptible.
- Everything else gets a state change, not an effect. The dots that pulse while
  something is running stay, because they are a status and not decoration.
- Animate only `transform` and `opacity`. The width transitions Phase 1 finds move to
  a transform or to a grid-template change with a bounded frame cost.
- `prefers-reduced-motion` keeps its blanket rule, and the authored moment degrades
  to an instant state change rather than disappearing.

Acceptance:

- Zero raw durations or curves in `static/style.css`; a guard test fails if one
  returns.
- The authored moment is observable in a render at 60fps with no layout thrash, and
  absent under reduced motion.
- Every interactive control has hover, active, focus-visible and disabled states, and
  keyboard focus is visible on all 20 themes.

## Phase 7 - Controls, states and browser surfaces - DONE (2.35.2)

The four surfaces are declared once, from tokens, and pinned by
`tests/test_surfaces.py` (10 tests; plants caught: the Firefox pair deleted, a theme missing
`--scroll-hover`, a literal in `::selection`, a hard-coded scrollbar, a literal caret, an
`outline: none` with nothing drawn in its place, a shrunk touch target, a weakened focus
ring, and a per-selector `::selection` rule).

- Firefox scrollbars exist now: `scrollbar-width: thin` and
  `scrollbar-color: var(--scroll) transparent`, because Firefox implements none of the
  WebKit pseudo-element API and was showing a system-grey bar against every theme.
- The browser pane's `::selection` override is gone, and the allow-list for per-selector
  selection rules is pinned empty.
- Narrow layout: the transcript's disclosures (`.work-toggle`, `.reason-toggle`,
  `.tool-head`, `.qd-act`, `.msg-edit`, `.session-item`) are 44px at 390px. Measured in a
  browser: tool head 44, work toggle 44, composer 82.
- `dg-toggle` stopped being a free pass. It is the icon-control dialect, and it is now
  checked against that shape (fixed square, transparent until hover, accent on the border)
  rather than excused by name.
- Tabular figures verified on the meter, the count, the tool card, the rail sum, the fold
  count, the snapshot figures and the session counts. Phase 1's "trash panel byte counts"
  was stale rather than a gap: there is no trash panel, and the byte figures that exist are
  the tool card's, which are mono.

Rendered evidence at 390px, four themes: caret equals the theme accent in each, selection
computes to accent-on-`--on-accent`, `scrollbar-color` resolves to the theme's `--scroll`,
and the composer's textarea reports `outline-style: none` while its container computes the
accent border plus a 32% accent ring.

### Phase 7 - Controls, states and browser surfaces (brief as written before the work)

Goal: the parts of a UI that show whether someone cared.

Do:

- Style `::selection`, caret colour, scrollbars and focus rings per theme, from
  tokens. Some of that is already there and some is not; Phase 1 lists which of the
  four exists on which surface, and the fix goes at the token level rather than as
  another per-selector rule.
- Tabular numerals wherever a number changes while you watch it: token counts,
  durations, context meters, byte sizes.
- One button idiom. `test_panel_cards.py` already pins the card control dialect; the
  same discipline extends to the rest, and the exceptions list shrinks rather than
  growing.
- Touch targets at 44px minimum on the narrow layout, without turning every row into
  a slab at desktop width.

Acceptance:

- A guard test asserts selection, caret, scrollbar and focus styling exist for every
  theme block, so a new theme cannot ship without them.
- Tabular numerals verified on the meter, the dashboard and the tool cards.

## Phase 8 - Icon set - DONE (2.35.3)

One set, authored in `static/app.js`, used everywhere. The contract (24x24 grid, stroke 2,
`currentColor`, round caps and joins, no fills, `aria-hidden`, `focusable="false"`) is
written once inside `icon()` rather than repeated per path, so it cannot drift.

Fifteen marks, not ten: the plan's ten plus `circle`, `parent`, `branch`, `external` and
`pin`, because the call sites Phase 1 counted need them. `trash` and `play` were kept by
giving them real work rather than leaving them drawn-but-unused: the session and folder
delete controls now show a trash mark instead of an X (the label always said Delete; the
picture said close), and `play` sits on the scheduler's Run now button.

Replaced: `▸`/`↰`/`↑`/`✓`/`○`/`×` in app.js, `✗`/`✓`/`→` in delegation.js, `×`/`✓`/`⎇`/`↗`
in git.js, `×` in harness.js, `×`/`★`/`☆` in platform.js, `✕` in index.html, and the
`content: "▸"`/`"▾"` disclosure arrows in the sheet, which are a rotated chevron now.
Twenty-nine inline SVGs that had been drawn at five weights (1.6, 1.7, 1.8, 2, 2.2) are at
2, and three duplicated paths in JS call the set instead of restating it. The delegation
caret turns from its own `aria-expanded` attribute rather than a transform written in JS.

`tests/test_icons.py` (10 tests) is the enforcement: glyphs in button positions, CSS
`content:` glyphs, statuses assigned as characters, one stroke weight, one grid, no svg
carrying its own colour, every icon control labelled, and the set used. The contract itself
is executed under node, following the pattern `test_esc_attribute_position.py` established,
so `fill="none"` and the throw on an unknown name are checked against output rather than
against the source that produces them.

Two follow-up commits finished the phase properly:

- An independent scan of every shipped string (comments stripped) found five glyphs the
  first pass missed, none of them a button: a running-tool prefix in delegation.js, a branch
  badge in git.js, four prose arrows in toasts and a placeholder, and the plan-mode hint. The
  test that catches them now covers all shipped strings, with one exception pinned by reason -
  git's ahead/behind `↑`/`↓`, which is git's vocabulary and carries numbers beside it - plus a
  second test that fails if an allow-listed character stops being shipped.
- The colour test read only the opening `<svg>` tag, so a `fill="#777"` on a child would have
  passed. It reads the element now. The two legitimately solid marks (the menu dots, the stop
  square) take `fill="currentColor"`.
- The render check ran against the real shell at device-pixel-ratio 1 and 2: 36 svgs, 21
  stroked, zero off-weight, zero off-grid, 13-18px from CSS.

Browser-verified: all fifteen marks render at 13px inside a button with stroke 2px,
`currentColor` inherited from the control's text colour and `fill: none`; geometry is stable
at `--force-device-scale-factor=2`. Bounding boxes run 6-17 units of the grid, so nothing
draws empty.

### Phase 8 - Icon set (brief as written before the work)

Goal: stop typing characters where the rest of the app draws paths.

Do:

- One authored inline SVG set, single stroke weight, currentColor, sized from the
  scale: close, check, arrow, chevron, plus, trash, play, stop, warning, info.
- Replace every occurrence Phase 1 counted: the close control in the overlays, the
  check and cross in git, the arrow in delegation, and the four in platform.js. The
  count is recorded in Findings rather than guessed here.
- Each gets an `aria-label` or visible text. A glyph that reads as a character to a
  screen reader is not an icon.

Acceptance:

- No Unicode glyph in a control position anywhere in `static/`, enforced by a test
  that greps for the specific characters.
- Every icon shares one stroke weight and one grid, checked in a render at 1x and 2x.

## Phase 9 - Copy pass - DONE (2.35.5)

`check_prose --all`: 0 banned, 0 warnings across 60 files. Phase 1 recorded 2 banned and 45
warnings, so the ceiling held with room.

The 2 banned hits were em dashes inside regex character classes in app.js, where the dash is
data. They are \u2013/\u2014 escapes now, and the installer's virtualenv warning - which carried
both a bare ` - ` and a sentence explaining itself by negation - says what Tacit wants and why.

UI strings first, then the docs. Five shipped strings argued with themselves (the pinned
shell-overlap note, the scheduled-task confirm, the persona placeholder, two comments), eight
settings descriptions were cut to what happens / when it applies / what it costs (the autonomy
dial from 50 words to four clauses, the schedule, persona modes, mid-turn guidance, the
analyzer, proposals, memory modes, shell overlap), and three error strings gained the recovery
they lacked: the queue action failure says the message stays in the queue, and both 'could not
load the new session' paths say to reload or open it from the list.

`tests/test_ui_copy.py` (9 tests) is the anti-rot piece the acceptance asked for. It extracts
the strings a person reads from attributes, toasts, notes, confirms, `textContent` writes and
control labels, then runs the brief's denylist - imported from `scripts/check_prose.py`, not
restated - and fails the two judgment warnings outright for UI copy. Em dashes: ratcheted to
zero with the one-per-500-words budget asserted beside it. Controls name an action, scoped to
buttons and options, because status copy is allowed to say what happens next. Errors: a way
out unless the call ends in a server message, and no invented cause (firewall, proxy, DNS).
The extractor must find 120+ strings and four known words, so a silent regex failure reports
itself. Six plants caught: banned word in a toast, 'X, not Y' in a tooltip, an em dash in a
placeholder, a button reading 'Chatting will start', an error stripped of its recovery, an
error blaming the network.

One instrument bug surfaced on the way: check_prose listed site/md under the documentation set
and site under the string set, so every docs page was scanned twice and 12 warnings were
really 7. The counts are the acceptance's trend line, so the double count was fixed rather
than worked around.

### Phase 9 - Copy pass (brief as written before the work)

Goal: every string a person reads, rewritten once, by the rules, and then left
alone.

Do:

- Controls name their action: "Save changes", not "Changes will be saved".
- Errors name the problem and the recovery. `tests/test_error_classes.py` and the
  provider categories from the last plan are the source of truth for what the
  transport can actually say; nothing claims more.
- Settings descriptions lose their essays. Each one answers: what happens, when it
  applies, and what it costs. Where a description currently explains a design
  decision, the decision moves to `DESIGN.md` or a code comment.
- Banned vocabulary and the rule of three get swept from UI strings, tooltips,
  toasts and empty states. `scripts/check_prose.py --all` covers the files; the
  strings inside JS are in its scope already.
- Em dashes: at most one per 500 words across the UI strings, which given how many
  of them currently use one means rewriting most of them with commas, colons or a
  second sentence.

Acceptance:

- `check_prose.py --all` shows no new banned patterns and the warning count does not
  rise above the number recorded in Phase 1.
- A test asserts no UI string contains a banned word, so the sweep cannot rot.

## Phase 10 - Distill the Appearance panel - DONE (2.35.6)

Four commits, each verified in a browser rather than by reading the diff.

**The card is the theme.** The 30px gradient chip and its 20 `.sw-<theme>` rules are gone: a
card now nests `data-theme`, so its ground, its accent badge, its `--on-accent` pill, its muted
tier and its hairline are resolved by the theme block. That deleted the stylesheet's only
excuse for a colour literal outside a token region, and `test_color_tokens` now asserts that
region is *empty* rather than bounded at forty. Measured: five previews render five distinct
grounds and accents, each from its own block.

**Filter and pin.** An `All / Dark / Light` segment (stored in `tacit.tone`, falling back to
All when a tone no longer exists) and the worn theme leads its group. The first version of the
pin was wrong in a way only running it caught: `cur` is an id string, so `[cur, ...rest]` put a
string where a theme object belonged and the `.tone` filter dropped the current theme from its
own group. `TestAppearancePanelOrdering` now runs the real `inTone()` under node for three worn
themes and asserts the leader, the membership and the absence of leaks; two plants confirm it.

**Density moved, the essay cut.** Density left General and sits beside report mode, because
theme, density and report mode are one question. The report-mode description went from ~200
words to two sentences; every decision it carried was already written in `settings.md`, which
is where a decision belongs. `settings.md`'s own density line was wrong (it claimed density
changes how much of a tool result shows before you expand it) and now states what the tokens
actually move.

**Two layout bugs at 390px.** The settings row squeezed its description to 53px wide against a
319px column; below the breakpoint it takes the full width under its name (measured 362x53,
overflow 0 at 390/760/1440). The switch is a 38x20 picture of a switch, so its hit area now
extends to 54x44 via a pseudo-element on the narrow layout only - confirmed with
`elementFromPoint` above, below and beside the drawing, and absent at 1440px.

**Guard:** `TestAppearancePanelDialect` asserts the preview is a specimen rather than a nested
card (`--bg`, `--rd-3`, no shadow), that the active card carries state on border and check only
(no side bar, no capitals), and that the tone filter is labelled rather than introduced by a
kicker. Five plants caught. Keyboard at 390px: 9 focusable controls, 0 without a visible ring,
each ring drawn in the right accent.

### Phase 10 - Distill the Appearance panel (brief as written before the work)

Goal: the panel that picks the look should itself look like it was designed.

Do:

- Twenty cards is a wall. Group by tone, then let the person filter to the tone they
  are in, with the current theme pinned at the top of its group.
- Each card shows its own ground, accent and a real sample line, so the choice is
  made on the render rather than on the hint.
- Report mode and transcript density stay beside the theme, because they are the
  same decision: how much of the screen is working and how much is answer.
- No nested cards, no kicker label above the group heading, no side bar on the
  active card. The active state is carried by the existing border and check, tinted
  from the theme's own accent.

Acceptance:

- `test_panel_cards.py` passes with the card dialects it pins, and the exceptions list
  does not grow.
- The panel is usable at 390 px without horizontal scroll, with keyboard only.

## Phase 11 - Performance and weight - DONE (2.35.7)

Measured first, on a 240-row transcript at 1440px built to the shape a long session actually
reaches (each row a work fold with three tool cards and a report). Theme switch, forced style +
layout flush: median 111ms, max 146ms.

Two candidate causes, separated by A/B rather than guessed. Suppressing transitions for the
frame took it to 36.7ms, so the mass colour transition was about two thirds. `content-visibility:
auto` on `.msg` took it to 0.7ms, and with that in place the transition question stopped mattering
at all. The rule went on the rows, never on `.messages`: a contained scroller hides the contents
it exists to scroll. After the change, same probe: median 1.2ms, max 2.4ms.

Checked for the damage containment can do, in the browser: row geometry unchanged, a deep row
scrolled to lands at the top with its real height (291px), the message body stays inside its row,
the absolutely positioned edit control stays on its row rather than the scroller (26x26), opening
a tool card costs 1.9ms, and layout shift across 30 streamed insertions is 0. The honest cost is
recorded in the design page: scrollHeight is an estimate until a row is reached (49,019px for 240
rows, 69,744px after all have rendered once), which is why the intrinsic size carries `auto`.

The plan's other line for this phase - the 540px floor against a 390px viewport - turned out not
to be a floor problem. Dropping the floor made things worse in kind: the box stopped overflowing
and eleven 44px controls started spilling 182px past the viewport. The bar now wraps below 820px
(264 sidebar + 540 floor = 804, so 760 was a 44px trap that measured as 40px of overflow at 768),
the title keeps its line, and the workspace chip and snapshot button shed. Zero overflow and no
spill at 360, 390, 768, 820, 900 and 1440.

Dead rules: 18 classes nothing emits, 16 rules, 1,983 bytes. One of them was a bug rather than
weight - the sheet styled `.br-role-user` and three siblings while brain.js emits
`br-role br-${role}`, so the prompt console's role chips have been uncoloured since that markup
was written. Renamed, confirmed in a browser.

Weight budgets re-measured and re-pinned at the file's own convention (measured + ~4%): the page
is 660,389 / 185,612 and the four budgets had drifted to 1.1-1.8% of headroom, which the file's
notes call "spent, not warning".

`tests/test_css_integrity.py` (10 tests) exists because this phase's first trim deleted rule spans
by index while mutating the file, shifting every later offset and producing
`font-family: var(-irection: column;` in three places. The browser read 382 rules where 889
existed and no test noticed, because each test reads only its own region. Nine plants caught.

**Against the acceptance line "style bytes go down or hold while theme count goes up":** read as
"smaller than before the theme work" (148,480 B with 4 themes) it is unreachable, and the number
is recorded rather than quietly dropped. Sixteen theme blocks at ~1.5 KB each are the product
this plan asked for. What the phase did instead: -1,983 B of dead rules, the 20 swatch gradients
whose removal closed the stylesheet's colour-literal exception, a style.css ceiling pinned at its
size entering the phase, and a switch 90x cheaper.

### Phase 11 - Performance and weight (brief as written before the work)

Goal: smoother, and smaller than the budget allows.

Do:

- Measure first: paint on theme switch, transition cost while a turn streams, and the
  layout shift when a tool card opens. Fix what measures, not what looks slow.
- Theme switch must be one property change on `<html>`, with no re-layout of the
  transcript. If it re-lays out, find which transition is animating a geometry
  property and stop it.
- Trim dead rules the theme deletion exposed. `static/style.css` should come out of
  this smaller than it went in, even with the new themes added.
- Re-measure the page weight and raise or lower the budgets in
  `tests/test_frontend_weight.py` with the note that file asks for.

Acceptance:

- Style bytes go down or hold while theme count goes up.
- Theme switch measured under 16ms at 1440 px on a long transcript.

## Phase 12 - Documentation, version, handoff - DONE (2.36.0)

The minor the plan reserved for the set of phases that ships a theme system. Phases 4 and 5
built twenty worlds; 6 to 11 made the interface behave as one author; this one writes down what
is now true.

**Hosted demo fixed on the way.** `site/assets/demo.js` still built its picker from
`.theme-dot sw-<id>` classes that Phase 10 deleted, so the documentation had been showing twenty
invisible chips, a tone group for the High-contrast pair deleted in Phase 2, and an `INK` map
naming four grounds while twenty ship. It mirrors the app now - nested previews, the tone filter,
the pinned card, `theme-color` read back from the sheet - and renders 20 distinct grounds and 20
distinct accent fills in a browser. The class-name check that missed it only looked at
`classList`; it reads markup strings now, and two plants confirm it catches the exact shape that
shipped.

**Pages changed, with the reason each needed it:**
- `settings.md`: the Appearance tab's row and section rewritten against the code, every claim
  cited to the lines that implement it (grouping 121-131, segment 153-157, filter fallback
  128-131, pinning 134-141, card 106-116 with style.css:3251, preview release 206-213).
- `interface.md`: the picker paragraph it never had.
- `data-and-privacy.md`: a second table. The page answered "what does Tacit store" from the
  server's side only, while nine `localStorage` keys - one of them new in this plan - live in the
  browser. The two that must not be there (report mode, memory budget) are named where a reader
  would look.
- `design.md`: the last **Open** item closed in Phase 11, the hosted site's own `nocturne` shell
  named once beside the app's `graphite` default, and a section-by-section map of which test
  enforces which rule - with two sections saying plainly that they hold stances with no number
  to assert.

**Citations corrected rather than trusted:** six in the new enforcement map landed on a `return`
statement, a dict comprehension, two mid-test lines, a blank line and the wrong test. The
palette section's three `app.js` ranges had drifted into comments during this plan's edits.

**Acceptance.** `test_docs` green: no citation on a blank line, no citation past EOF, every
exception still needed, published figures re-derived (the 28-token claim, the profile table, the
standing-prompt length). `check_prose --all`: 60 files, 0 banned, 0 warnings. Suite 2515 tests,
7 failures, all seven pre-existing before this plan began (`test_evidence` x3,
`test_mechanism_switches` x2, `TestCommitIdentity` x2) and untouched by it.

**What a reader gets from the docs alone:** which control does what, why the picker looks the way
it does, what each motion step costs and why 220ms is the card beat, and which of those numbers a
test will argue with them about.

### Phase 12 - Documentation, version, handoff (brief as written before the work)

Goal: the published pages say what is now true.

Do:

- `site/md/interface.md` and `site/md/settings.md` describe the Appearance tab as it
  is after the work, with citations to the lines that implement it.
- `site/md/data-and-privacy.md` keeps `tacit.theme` in `localStorage` accurate.
- The hosted site keeps its own `nocturne` shell (that is the documentation's world,
  not the app's default) and says so once, so a reader does not conclude the app
  shipped in a different colour than it did.
- `scripts/build_site.py` re-run, `site/assets/app.css` re-copied.
- `DESIGN.md` final, and every rule in it enforced by a test or explicitly marked as
  a judgement with the reason.
- Version bump, commit, push.

Acceptance:

- `test_docs` green, no citation lands on a blank line, no published figure is
  stale.
- A person who has never opened the code can pick a theme, understand the motion, and
  explain what each control does from the docs alone.

---

## Order and why

Phases 1 to 3 are measurement, deletion and documentation: they make the rest
cheap. Phases 4 and 5 build the theme set the rest of the work is judged on.
Phases 6 to 8 are the craft floor, and they are the ones that show. Phase 9 is
the writing, kept late so it describes the finished controls rather than the
current ones. Phases 10 to 12 close it out.

Each phase is one commit or two, pushed as it lands.

## What no phase may do

- Add a dependency, a build step, or a font fetched from a network.
- Change a theme by editing the scale. Themes paint surfaces.
- Ship a theme that passes its tests but not its render.
- Introduce a card inside a card, a gradient on text, a glyph in a button, or a
  string that says "seamless".
- Widen the exceptions list in a guard test to make a phase pass. The exception is
  where the argument goes, and the argument has to be true.

---

## Findings

Measured 2027-01-01 on the shipped tree (`0ce3fb9` + the trilingual README commits).
Two sources: the stylesheet and scripts parsed for token and pattern facts, and real
Chromium renders at 1440 / 1024 / 390 px of the running app plus a shell that loads
`static/style.css` and measures computed styles per theme. Where a number comes from
the shell rather than the app itself it says so, because a synthetic DOM flatters a
layout the real app may fix elsewhere.

### Themes

22 `[data-theme]` blocks: 13 dark, 9 light, including the AAA pair. The stylesheet and
the `THEMES` registry in `static/app.js` agree exactly, with no orphan id on either side.
Every theme declares the full token set, none redefines the scale, and ground-to-raised
separation sits
between 1.05 (kinpaku-dark) and 1.10 (slate, contrast-light) - consistent, none too
faint to read as a surface.

### Contrast

`--fadetext` against its own ground measures **3.36 to 4.11 in 19 of 22 themes**, below
the 4.5 floor. Only `slate` (5.6), `contrast` (12.0) and `contrast-light` (10.9) clear
it. That token is what actually renders as quiet text: the composer hint, the session
filter's placeholder, `.xs-meta`, `.theme-group-label`. Body (13.4-21.0) and secondary
(5.9-17.1) clear AA everywhere, so the failure is confined to the deliberately quiet
tier - which is still the tier a person has to read to know what a control costs.

### Motion

22 raw duration or curve occurrences on 11 lines, sitting beside a complete `--dur-*` /
`--ease-*` scale that 90% of the sheet already uses. Five keyframes: three are status
pulses (`s-dot-pulse`, `tokPulse`, `dgPulse`) and earn their place, `toast-in` is an
arrival, and `ask-hint-flicker` animates `border-color` and `box-shadow`, which is paint
work per frame. Three transitions animate `width` (style.css:1467, 5007, 5246) - layout
every frame. The blanket `prefers-reduced-motion` rule at 6090 does cover animations and
transitions, and it is the right shape: one rule, not per-selector opt-outs.

### Icons

Nine controls whose entire content is a typed character - `▸` (app.js:3437), `×`
(app.js:4239, git.js:212, harness.js:296, platform.js:513, 1133, 1526, 1853), `✕`
(index.html:159) - plus two state glyphs (`✓`/`○` at app.js:3520, `✓`/`✗` at
delegation.js:117). Everywhere else the app draws its own SVG paths, so the mixed
language is visible rather than merely inconsistent.

### Browser surfaces

Selection is themed once, globally, from `--accent` and `--on-accent`; one override
(`.br-doc::selection`) uses `--bg-hover` instead, so a second selection colour exists in
one panel. Caret colour is themed. Scrollbars are styled for WebKit only - four rules, no
`scrollbar-color` or `scrollbar-width` - so Firefox shows default bars against a tinted
ground. Focus-visible has one global 2px accent ring and five `outline: none` rules; four
are documented and paired with a strengthened container indicator, which is the correct
pattern, and one is a duplicate of another (`.session-search input` at 3617 and its
`:focus-visible` at 3623).

### Typography

`--mono` is declared 74 times against `--font` at 3, so the chrome reads as monospace by
count rather than by choice, and both stacks are system faces. `tabular-nums` appears at
10 selectors; the context meter, the token counts and the tool-card durations are covered,
the byte sizes in the trash and snapshot panels are not.

### Layout

`.main { min-width: 540px }` (style.css:1308). The comment above it explains how that
number was measured, and it is the right number for the top bar. It is also above the
narrowest viewport the shell supports: in the rendered shell at 390px, `main`'s right edge
lands at 540, so the column overflows by roughly 150px. The sidebar goes absolute below
760px, which removes the second cause but not the floor.

### Weight

677,206 raw / 187,516 gzipped across `static/`, against budgets of 672,000 / 188,000 for
the page and 704,000 / 195,000 shipped. The page figure is at the line the last
measurement raised it to, with about 1.4 KB of room left before the budget is a warning
rather than a fact.

### Strings

`check_prose.py --all` reports 2 banned hits (both inside regex character classes in
app.js, where the em dash is data, not prose) and 45 warnings. The warnings are
concentrated in the settings and configuration pages, which is where the UI copy lives.

### Suite baseline

2447 tests, 7 failures, unchanged from the tree before this plan: 3 in
`test_evidence`, 2 in `test_mechanism_switches`, 2 in `TestCommitIdentity`.

### What each later phase now has to answer

- ~~Phase 4: the `--fadetext` floor~~ **closed in Phase 4**: 4.5:1 guard added, all eleven
  grounds raised and render-verified. Phase 5 carries the same floor into the light set.
- Phase 6: 22 raw durations to zero, `ask-hint-flicker` off paint properties, the three
  `width` transitions moved to transform or a bounded grid change.
- Phase 7: `scrollbar-color` and `scrollbar-width` for Firefox, the duplicate
  `outline: none` removed, `tabular-nums` on the byte counts, and the second selection
  colour either justified in `DESIGN.md` or gone.
- Phase 8: eleven glyph occurrences to authored paths, one stroke weight.
- Phase 9: the 45 warnings brought down, never up, and the banned list swept from UI
  strings with a test behind it.
- Phase 11: the 540px floor reconciled with a 390px viewport, and the weight budget
  re-measured after the theme cut rather than nudged.
