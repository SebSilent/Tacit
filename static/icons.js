/* The icon set, as its own file.

It lives here rather than inside app.js because app.js is one IIFE: its top-level
declarations are private to that closure. `esc` is copied into git.js, platform.js,
harness.js and delegation.js for the same reason, and a copied function is a second
implementation to keep in step. A leaf script that publishes one `icon()` is the shape
transport.js and markdown.js already use.
*/
(() => {
  /* ── icons ─────────────────────────────────────────────────────────────────────
     One set, drawn here, used everywhere a control needs a mark. Before this the app
     spoke two languages at once: 35 inline SVG paths in the shell, and nine controls
     whose entire content was a typed character - `×`, `▸`, `✓`, `○`, `✗`, `↗`, `⎇`,
     `★`. A character is not an icon: it renders at the font's weight instead of the
     set's, it shifts by a pixel between platforms, it inherits the wrong optical size,
     and a screen reader says "multiplication sign" where a person needs "Remove".

     The contract, and every path below obeys it:
       - a 24x24 grid, drawn to sit on whole and half units so 1x rendering is crisp
       - stroke width 2, the weight the shell's own icons already use most
       - `currentColor`, never a colour of its own: an icon takes the text colour of the
         control it is in, which is what makes the hover states work without a rule each
       - round caps and joins, so a corner is a corner and not a spike
       - no fills, so the same path reads at 14px and at 20px
       - `aria-hidden`, because the icon is not the label: the control carries a
         `title`/`aria-label` or visible text, and a glyph that reads as a character to
         assistive tech is not an icon at all.

     `icon(name)` hands back a markup string, since every call site here is assembling
     string. It is a function rather than 15 constants so the contract above is written
     once and cannot drift between icons.
     ───────────────────────────────────────────────────────────────────────────── */
    const ICON_GRID = 24;
  const ICON_STROKE = 2;
  const ICON_PATHS = {
    close:    '<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>',
    check:    '<path d="M5 12.5l4.5 4.5L19 7"/>',
    circle:   '<circle cx="12" cy="12" r="7"/>',
    arrow:    '<path d="M4 12h14M12.5 6.5L18 12l-5.5 5.5"/>',
    chevron:  '<path d="M9.5 6l6 6-6 6"/>',
    parent:   '<path d="M11 20v-8M11 12l-4-4 4-4M11 12h5a3 3 0 0 1 3 3v5"/>',
    branch:   '<circle cx="7.5" cy="6" r="2.5"/><circle cx="7.5" cy="18" r="2.5"/><path d="M7.5 8.5v7"/><path d="M7.5 12h4a5.5 5.5 0 0 0 5.5-5.5V6"/>',
    external: '<path d="M14 5h5v5M19 5l-8 8"/><path d="M18 13.5V18a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4.5"/>',
    pin:      '<path d="M12 3.5l2.4 5.1 5.6.7-4.1 3.8 1.1 5.5L12 15.9l-5 2.7 1.1-5.5L4 9.3l5.6-.7z"/>',
    plus:     '<path d="M12 5.5v13M5.5 12h13"/>',
    trash:    '<path d="M4.5 7h15M9.5 7V4.5h5V7M6.5 7l1 13h9l1-13M10.5 11v5.5M13.5 11v5.5"/>',
    play:     '<path d="M8 5.5l11 6.5-11 6.5z"/>',
    stop:     '<rect x="7" y="7" width="10" height="10" rx="1.5"/>',
    warning:  '<path d="M12 4.5l8.5 15h-17z"/><path d="M12 10v4"/><path d="M12 16.6v.9"/>',
    info:     '<circle cx="12" cy="12" r="8"/><path d="M12 11.5v5"/><path d="M12 8v.9"/>',
  };
  function icon(name, cls) {
    const d = ICON_PATHS[name];
    if (!d) throw new Error('unknown icon: ' + name);
    return `<svg viewBox="0 0 ${ICON_GRID} ${ICON_GRID}"${cls ? ` class="${cls}"` : ''} fill="none"`
         + ` stroke="currentColor" stroke-width="${ICON_STROKE}" stroke-linecap="round"`
         + ` stroke-linejoin="round" aria-hidden="true" focusable="false">${d}</svg>`;
  }
  window.icon = icon;
  window.TacitIcons = { icon: icon, paths: ICON_PATHS, GRID: ICON_GRID, STROKE: ICON_STROKE };
})();
