# Design

The visual system: where colour lives, what a theme is allowed to change, which
contrast a surface has to clear, and what the interface refuses to do. This page is
the specification a contribution is measured against. Where a rule has no check
behind it yet, the page says so and gives the number, because a document that
describes an ideal while the code does something else is how a design system rots.

## The surface and its mode

Tacit is an operate surface with a reading surface inside it. You are not looking at a
page; you are watching a program of work. The transcript is the artifact and everything
else (sidebar, composer, settings overlay, panels) is chrome whose job is to get out of
the way and to report state honestly.

Three consequences:

- Familiar patterns are used rather than invented. A tool card looks like a tool card in
  every theme, because recognition is the feature.
- Density is a function of what the reader is doing. The transcript is the densest thing on screen
  because it is the thing you read.
- Motion is information or it is nothing. A transition says that something moved,
  appeared, or is working. Nothing animates to look alive.

The first two consequences are stances rather than rules: "familiar patterns" and "the
transcript is the densest thing" have no number to assert, and pretending otherwise would put a
test in place of a decision. What is checked is what follows from them - the card dialects
(`tests/test_panel_cards.py:213`), the spacing ladder the transcript sits on
(`tests/test_surfaces.py:230`), and the motion scale's job-per-step pinning
(`tests/test_motion_contract.py:66`).

## Where the palette lives

One file. `static/style.css` opens with a `:root` block carrying the scale (type,
spacing, radius, tracking, motion, elevation) plus the two theme-independent colours
`--on-accent` and `--shade` (`static/style.css:13-20`). Below it sits one
`[data-theme="…"]` block per world, twenty today: ten dark and ten light. Three dark
worlds and one light world survived the cut (`static/style.css:124`,
`static/style.css:155`, `static/style.css:186`, `static/style.css:441`); the rest were
authored from the contract rather than regenerated from each other, darks at
`static/style.css:218` onward and lights after the surviving paper world.

`static/app.js` holds the registry of id, name, tone and hint (`static/app.js:83`), and
`graphite` is the default (`static/app.js:105`). The theme is applied by setting
`data-theme` on `<html>` from `localStorage` under `tacit.theme`
(`static/app.js:136-141`, `static/app.js:487-490`). A stored id that no longer ships is
carried to the nearest surviving world by tone and then ground lightness
(`static/app.js:118-134`) rather than falling through to the default, because a person who
chose a light theme should not be woken by an upgrade onto a dark one.

The hosted documentation keeps its own world: `nocturne`, set in the page template
(`scripts/build_site.py:37`). The app itself ships `graphite`, so the two differ on
purpose: this is the documentation's shell. Say it once here so a reader comparing the site to a
fresh install does not conclude the default moved.

Nothing is downloaded: no font, no icon set, no stylesheet from another host, asserted per
page (`tests/test_frontend_weight.py:432`). Both stacks are system faces, so a stack naming a
font the app does not ship would be a promise it cannot keep. The registry, the default, the
carried ids and the cascade order that lets a theme override `--on-accent` are each pinned by
`tests/test_style_themes.py:222`, `tests/test_style_themes.py:252` and
`tests/test_color_tokens.py:144`. That is a constraint the type system
works inside rather than around: hierarchy comes from size, weight and measure.

## The token contract

A theme declares 28 tokens, all of them, every time. The set is compared against the
default's declared set and a difference fails the run
(`tests/test_style_themes.py:222`), so a theme cannot skip a surface and inherit one by
accident.

| Group | Tokens |
|---|---|
| Ground | `--bg`, `--bg-2`, `--bg-3`, `--bg-hover` |
| Lines | `--line`, `--line-2` |
| Text | `--text`, `--muted`, `--fadetext` |
| Accent | `--accent`, `--accent-rgb`, `--on-accent`, `--accent-2`, `--accent2-rgb` |
| Bubbles | `--user-bubble`, `--user-bubble-text` |
| Status | `--err`, `--err-rgb`, `--warn`, `--warn-rgb`, `--ok` |
| Code | `--code-bg`, `--code-text` |
| Chrome | `--scroll`, `--scroll-hover`, `--select-arrow` |
| Composite | `--shade`, `--dim` |

Two rules with teeth:

- **A theme may recolour and re-shade; it may not re-space, re-type or re-time.** No
  theme block defines an `--fs-*`, `--sp-*`, `--rd-*`, `--tr-*`, duration or curve, and
  the guard is proven by appending a fake block that redefines `--sp-9` and asserting the
  test notices (`tests/test_style_themes.py:241`).
- **`color-scheme` matches the ground** (`tests/test_style_themes.py:252`). The browser
  picks form controls and default scrollbars from it, and the Appearance panel's tone
  label is read back out of the same property rather than written by hand, so the picker
  cannot disagree with the stylesheet.

The `*-rgb` companions exist because `rgba()` needs components and a theme that forgot
one would paint a stale colour from another world; each companion is parsed against its
hex and a mismatch fails (`tests/test_style_themes.py:342`).

## Contrast

Measured against each theme's own ground by `tests/test_style_themes.py:330`:

| Pair | Floor |
|---|---|
| `--text` on `--bg` | 4.5:1 |
| `--muted` on `--bg` | 4.5:1 |
| `--fadetext` on `--bg` | 4.5:1 |
| `--accent` on `--bg` | 3:1 |
| `--on-accent` on `--accent` | 4.5:1 (`tests/test_style_themes.py:164`) |

`--fadetext` now carries its own floor, 4.5:1, measured by the same loop
(`tests/test_style_themes.py:51`). It had none, and every world failed it: the four
survivors measured 3.77, 3.78, 4.11 and 3.81 before the dark set was authored, which is
the quietest tier of real text (the composer hint, the filter placeholder, search result
metadata) sitting under the bar the louder tiers clear. Every world now lands at or above the floor, derived from its own ground hue rather than
borrowed as one grey: 4.63 to 4.84 across the set, and higher on the two instruments below,
so the tier reads as part of the palette instead of a smudge over it.

One world in each tone group is an accessibility instrument, and the word has a number in
it: `graphite` for the darks, `chalk` for the lights, both held to 7:1 on text, secondary,
the quiet tier and the bubble's own text (`tests/test_style_themes.py:51`). The pair that
used to carry that promise in its *name* was deleted with the rest of the old set; these two
carry it in a measurement instead, and `graphite` is the default, so a person who never
opens Settings gets the instrument without choosing it.

A light theme is not an inverted dark one. Its accent has to be dark enough to hold 4.5:1
as text rather than 3:1 as a mark, and its raised surface has to separate from the ground by
luminance alone, because on paper a border is not what says "this is a card"
(`tests/test_style_themes.py:55`). Paper grounds carry a warm ramp and screen grounds a cool
one; mixing them inside one world is what makes a light theme look dirty.

## Ground, surface, float

Separation between page, card and floating panel is 1.05 to 1.10 in measured contrast.
Deliberately narrow: those levels describe position, not meaning, and a jump large
enough to read as a colour change reads instead as a different panel. Borders carry the
edge. Shadows are reserved for things that float above the page, and every shadow carries
an offset plus a soft blur mixed from the theme's own `--shade`, so a warm ground casts a
warm shadow rather than a black one (`static/style.css:97`). A zero-offset coloured halo
is decoration and is not used; `tests/test_style_themes.py:372` allows one pixel literal
in the whole sheet, in a shadow.

## Naming

Names come from material and light: `graphite`, `nocturne`, `kinpaku`. Never a mood,
never a genre, never an adjective that could describe two of them. A hint names the
ground and the accent (`warm graphite, petrol accent`) because that is what you are
choosing between, and a hint that names a feeling selects nothing.

Ordering is darks then lights, and the panel groups by tone from `color-scheme`, so a
mislabelled theme is a test failure rather than a confusing picker.

The picker shows a world rather than describing one. Each Appearance card carries the
`data-theme` it previews, with a nested sample line inside it, so the ground, the accent on a
badge, the accent filled under `--on-accent`, the muted tier and the hairline are all resolved
by the theme block itself. That is why the stylesheet holds no colour literals outside the
token regions: the twenty hand-copied `.sw-<theme>` gradients this replaced were a second,
unmaintained description of the same palette (`tests/test_color_tokens.py:120`).

The card stays a specimen rather than becoming a second container: `--bg` at `--rd-3` with no
shadow, where a `.card` is `--bg-3` at `--rd-5`. The active state is the border taking the theme's own accent plus the
set's check; no bar down one side, no capitals (`tests/test_panel_cards.py:392`).

## Motion

Four durations and three curves, all in `:root` (`static/style.css:84`):

| Token | Value | Job |
|---|---|---|
| `--dur-1` | 90ms | press and hover feedback |
| `--dur-2` | 150ms | colour, border, small transform |
| `--dur-3` | 220ms | a card or panel changing shape |
| `--dur-4` | 320ms | an overlay arriving, the sidebar |
| `--ease-out` | `cubic-bezier(.16, 1, .3, 1)` | default; arriving things decelerate |
| `--ease-soft` | `cubic-bezier(.33, 1, .68, 1)` | larger travel |
| `--ease-in-out` | `cubic-bezier(.65, 0, .35, 1)` | state that returns |
| `--cad-status` | 1.4s | how often a *still running* indicator repeats |
| `--cad-brief` | 1.1s | a one-shot cue that asks for attention and stops |
| `--cad-stagger` | 40ms | the offset between siblings arriving as a group |

The cadences are not durations. A duration is how long a state change takes; a cadence is
how often a status repeats while you watch it, and folding the two into one scale is how you
end up with a pulse that reads as a transition nobody asked for.

- Only `transform` and `opacity` animate, with one exception written down rather than
  granted: the two shell columns transit `width` because their width *is* the interaction,
  and both declare `contain` so the frame cost is bounded to the panel instead of the
  transcript (`tests/test_motion_contract.py:118` fails a box-property transition that
  does not). The token meter and the tool rail are `scaleX` on a unitless custom property.
- One authored moment, and it belongs to the turn. A turn's work opens as a card, stays
  open while it runs, and closes under the answer (`static/style.css:5965`). Three beats:
  the fold expands on a `grid-template-rows` track over `--dur-3` while the calls rise into
  it staggered by `--cad-stagger` and capped at three; nothing animates while it runs except
  status; then the collapse lands and the answer rises one `--dur-2` later, so the collapse
  reads as what made the room. It is interruptible because it is transitions and not a
  queue: a new turn arriving mid-collapse retargets from the current frame. The landing
  keyframe moves position only: an answer caught mid-fade is an answer nobody can read.
  Measured in a browser: at half the collapse the box is 5px of its 163px, the ring's
  animation delay is 150ms, and under `prefers-reduced-motion` the same toggle collapses in
  .01ms with the delay zeroed, still hiding its content, still a disclosure.
- Status pulses stay, because they are a state and not an effect: the session dot, the
  delegation dot and the context meter pulse only while something is genuinely running.
- One blanket `prefers-reduced-motion` rule at the end of the sheet
  (`static/style.css:6088`) switches animations and transitions off in a single place.
  The per-selector version is the one that rots, and it had already rotted here: the
  session dot had an off state while the meter, the delegation dot and every width
  transition did not.
- Raw durations and curves are gone from the sheet: 22 across 11 lines became zero, and a
  guard counts them (`tests/test_motion_contract.py:87`). The blanket reduced-motion rule is
  the only place a time is written, because its job is to overwrite them.

## Icons

One set, authored in `static/app.js:3214`, used everywhere a control needs a mark. The
contract is written once inside `icon()` rather than repeated per path, so it cannot drift
between icons: a 24×24 grid, `stroke-width="2"`, `currentColor`, round caps and joins, no
fills, `aria-hidden="true"` and `focusable="false"`. Fifteen marks: close, check, circle,
arrow, chevron, parent, branch, external, pin, plus, trash, play, stop, warning, info.
Circle, parent, branch, external and pin are additions the counted call sites needed; the
set that cannot describe the app's own controls is decoration.

The typed characters are gone. Nine controls whose entire content was a character (`×`,
`✕`, `▸`, `↰`, `↑`, `⎇`, `↗`, `★`/`☆`) and two state glyphs (`✓`/`○`, `✓`/`✗`) now draw
paths, and the CSS `content: "▸"` that made a disclosure arrow out of a font glyph is a
rotated chevron instead. Twenty-nine inline SVGs that had been drawn at five different
stroke weights (1.6, 1.7, 1.8, 2, 2.2) are at 2. Three duplicated marks in JS (an X, a
plus, a caret) now call the set rather than restating it, and the delegation caret turns
from its own `aria-expanded` attribute instead of a transform written in JS.

A second sweep, written as a test rather than as a checklist, went through every string in
`static/` after comments are stripped and found five more the first pass missed, none of them
a button: a running-tool prefix in the delegation panel, a branch badge, four prose arrows in
toasts and a placeholder, and the plan-mode hint. The rule that catches them now is broader
than the button rule (`tests/test_icons.py:216`), with one exception pinned by reason: git's
ahead/behind readout keeps `↑`/`↓`, because that pair is git's own vocabulary, the numbers
beside it carry the meaning, and a drawing there would be slower to read than two characters.
A second test fails if an allow-listed character stops being shipped, so an exception cannot
outlive its reason.

An icon is never the label. Every control that draws one carries `title` or `aria-label`,
or has visible text beside it, and a test checks the tag rather than the rendered DOM
because the markup is built in strings (`tests/test_icons.py:181`). A screen reader reading
"multiplication sign" where a person needs "Remove" is the bug the sweep was for.

Two marks are solid instead of stroked, on purpose: the session menu's three dots and the
stop square. Both take `fill="currentColor"`, and the colour test reads the whole element
rather than the opening tag so that a literal colour cannot hide on a child path.

Verified in a browser on the real shell at device-pixel-ratio 1 and 2: 36 svg elements, 21
stroked, none off the single weight, none off the 24 grid, sized 13 to 18px by CSS rather
than by attributes.

## Browser surfaces

Four surfaces, each declared once, each reading a token, and each pinned by a test
(`tests/test_surfaces.py:111`):

- **Selection** takes `--accent` with `--on-accent` globally (`static/style.css:807`). The
  browser pane used to override it with `--bg-hover`, a background token doing a selection's
  job: on a dark ground that is a slightly lighter rectangle, which reads as a hover state
  nobody asked for. The override is gone, and the allow-list for per-selector
  `::selection` rules is pinned empty, so the next one arrives with a sentence.
- **Caret** colour is the accent (`static/style.css:820`), because a caret on a tinted
  ground is otherwise invisible.
- **Scrollbars** are styled for both engines: the three WebKit pseudo-elements
  (`static/style.css:846`) and the two properties Firefox actually implements,
  `scrollbar-width: thin` and `scrollbar-color: var(--scroll) transparent`
  (`static/style.css:867`). Firefox implements none of the WebKit API, so shipping only
  the first half meant a system-grey bar against every theme's ground.
- **Focus** draws a 2px ring from `--accent` with a 2px offset
  (`static/style.css:795`), and both accents clear 3:1 on all 20 grounds
  (`tests/test_style_themes.py:330`) so the ring is a non-text contrast pass rather than a
  hope. The four rules that set `outline: none` are each paired with a container that
  carries the indicator instead: the composer's textarea is the box, so `.composer`
  brightens its border and adds a 32% accent ring. Verified in a browser at 390px, where
  the outline style reads `none` and the container computes to the accent.

Numbers that change while you watch them are tabular or mono, tested on the meter, the
count, the tool card, the rail sum, the fold's own count, the snapshot figures and the
session counts (`tests/test_surfaces.py:230`). A mono stack counts on its own terms: its
digits are already fixed-width. Phase 1's note about "the byte counts in the trash panel"
was stale: there is no trash panel, and the byte figures that do exist are the
tool card's, which are mono.

## Layout

A 12-step spacing ladder on a 4-unit base, including the 2px middle steps an 8-only scale
misses (`static/style.css:48`). A 6-step radius ladder allowed to skip the grid at the
small end, because corners are optical. A 9-step type ladder at a 1.125 ratio, the band an
operate surface wants (`static/style.css:34`). Tracking in `em` only, four steps, widest
0.06em: a pixel tracking value means one thing at 10px and another at 20px, which is how
thirteen values that were all the same decision once ended up in one file.

The main column carries a measured `min-width: 540px` (`static/style.css:935`), derived
from the top bar rather than from a round number: eight 32px controls, their gaps, the
workspace glyph and the context bar, with the model line and running total already shed.
An earlier 400px floor was 90px short, and the controls landed on the panel beside them.
Below the floor the panels give, and the controls follow them.

Below 820px the bar takes a second form instead of a second problem: it wraps, the title keeps
its line, and the workspace chip and snapshot button shed. 820 is arithmetic, not taste - the
sidebar is 264px while in flow and the column needs 540, so a breakpoint at the drawer's 760
leaves a 44px band where the bar neither wraps nor fits. Measured at 360, 390, 768, 820, 900 and
1440: document overflow 0, no control outside the viewport, bar height 165 / 115 / 91 / 91 / 53 /
53. The desktop floor is untouched, because that is the case it was derived from
(`tests/test_surfaces.py:260`).

Transcript rows carry `content-visibility: auto` with `contain-intrinsic-size: auto 200px`
(`static/style.css:1633`), so the cost of a long session is proportional to the rows a person can
see rather than the rows a session holds. A theme switch on a 240-row transcript measured 111ms
before this and 1.2ms after. The scroller itself is never contained, because a scroller that
skips its contents has nothing left to scroll. The estimate is the price, and it stays honest
about being one: a row keeps its real height once rendered, so the scrollbar is an estimate only
until you arrive.

## Copy

The product's own language, active voice, the same words for the same thing everywhere.

- A control names its action: `Save changes`, `Remove`, `Run now`. Never `OK` on a button
  that deletes something.
- An error names the problem and the recovery. A provider failure is classified before it
  is shown, so the line says which category it is and keeps the raw response underneath;
  an unclassified one says it could not classify rather than inventing a cause.
- A description answers three things (what happens, when it applies, what it costs) and
  stops. Where a setting's copy explains a design decision, that sentence belongs on this
  page.
- Numbers come from the tool that measures them. A published figure in these pages is
  re-derived by a test on every run; a number in the interface comes from the server.
- The interface does not describe itself. It shows a byte count and a duration and lets
  you decide.
- No em dash in UI copy, and the budget the brief allows (one per 500 words) is asserted
  alongside a ratchet at zero, so the first one is a decision rather than an allowance the
  ratio happens to grant.

These four are not aspirations filed in a page. `tests/test_ui_copy.py` pulls the strings a
person reads out of `static/` - attributes, toasts, notes, confirms, `textContent` writes,
button and option text - and runs the brief's own denylist over them, imported from
`scripts/check_prose.py` so a rule added to the brief bites the interface on the same commit.
It fails the two patterns the brief treats as judgment calls in prose, because a tooltip has
no argument to preserve. Its extractor is required to find over 120 strings and the words
`Save`, `Delete`, `Close` and `session`, so a regex that quietly stops matching reports itself
instead of certifying the copy clean (`tests/test_ui_copy.py:72`).

## Refusals

Not taste. Each of these happened here.

- No nested cards. A card inside a card is a container apologising for itself.
- No gradient text. Weight or size says what a gradient is trying to say.
- No kicker above a heading. The heading is the label.
- No bar down one side of a rounded box. Use a full border, a tint, or a leading icon.
- No gray text on a coloured surface. Tint the secondary from that hue or from the
  foreground. Every world derives its text tiers from its own ground hue, which is what
  the floor above enforces rather than a colour picked by eye.
- No display face borrowed from the platform. There is no display face here by choice,
  and the constraint is stated rather than smuggled in as a heavy weight of the text face.
- No emoji or Unicode glyph as an icon. The nine that were are paths now, and
  `tests/test_icons.py` fails the next character that reaches a button.
- No modal for a task that needs neither interruption nor protected focus. The confirm
  dialog is the modal this app has; the rest are inline.
- No light-or-dark chosen by category instead of use scene. The picker offers both groups
  and remembers which one you are in.

## Keeping this page honest

Every number here is measured by a test or by the command that produced it. A rule with
no check is marked **open** and carries its count.

What enforces each section, so a contributor can find the argument instead of guessing at it:

| Section | Held by |
|---|---|
| The surface and its mode | judgement, named as such above; its consequences by `test_panel_cards.py`, `test_surfaces.py`, `test_motion_contract.py` |
| Where the palette lives | `test_style_themes.py`, `test_frontend_weight.py:432` |
| The token contract | `test_style_themes.py:222`, `:241`, `:252`, `:342`; `test_color_tokens.py:120`; `test_css_integrity.py:124` |
| Contrast | `test_style_themes.py:330`, `:51`, `:164` |
| Ground, surface, float | `test_color_tokens.py`, `test_css_integrity.py:124` |
| Naming | `test_style_themes.py` registry and carried-id tests; `test_panel_cards.py:392` |
| Motion | `test_motion_contract.py` (12 tests), `test_reduced_motion.py` |
| Icons | `test_icons.py` (12 tests) |
| Browser surfaces | `test_surfaces.py` (13 tests), `test_style_themes.py:330` |
| Layout | `test_surfaces.py:260`, `test_frontend_weight.py` for the weight ceilings |
| Copy | `test_ui_copy.py` (9 tests), `scripts/check_prose.py` |
| Refusals | each bullet names its own test; the two that remain judgement say so |

Three things this page does **not** claim. It does not say the numbers are right - a duration of 220ms is a
decision with a diff behind it, and no measurement proves it is the right one. It does not say a rule with a
test is a good rule; `test_the_guards_can_fail` exists in several files because a guard that
cannot fail is decoration. And it does not say the interface is finished: the sections marked
**open** are the ones where the code and the page disagree, and the count in each is the size of
the disagreement. A contribution that breaks a rule
either fixes the code or amends this page and says why in the commit message. The last
two palette changes left this page describing a world that had already moved twice, which
is the failure mode the marking exists to catch.

Next: [Interface](interface.md) for what the panels do, [Cost and profiles](cost-and-profiles.md)
for what a turn costs.
