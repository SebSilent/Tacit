"""The Bonsai edition of Tacit, served at /bonsai.

This is NOT a second UI and NOT a copy of Tacit. It serves the *real* Tacit
front-end (static/index.html and the same /static assets, /api routes and /ws
socket, all absolute paths that resolve against the parent server) with one
difference: a marker script that tells the shared front-end "you are the Bonsai
edition." Sessions created here are tagged `bonsai`, and the agent runs those
turns with session-episodic memory always on and the small-context capsule -
the 16k-window, big-memory behaviour - without touching the main app's defaults.

So /bonsai is literally Tacit (same files, same engine, same store, "upstream"),
adapted to the Bonsai 16k model. Enabling the plugin mounts it; the Plugins panel
links to it. Nothing here duplicates the 15k-line front-end, so it cannot drift.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse

from backend import config

# Injected before the app's own scripts so the shared front-end can branch on it
# at load time. One flag, default-off everywhere else: the main Tacit at "/" never
# sees it, so its behaviour is byte-for-byte unchanged. The badge/title are pure
# chrome added here so the Bonsai edition is visibly distinct without forking app.js.
_MARKER = (
    "<script>window.__TACIT_BONSAI__=1;"
    "document.addEventListener('DOMContentLoaded',function(){"
    "try{document.title='Tacit \u00b7 Bonsai';"
    "var b=document.createElement('div');"
    "b.textContent='BONSAI \u00b7 16k + memory';"
    "b.style.cssText='position:fixed;left:10px;bottom:10px;z-index:9999;"
    "font:600 11px/1 ui-sans-serif,system-ui;letter-spacing:.04em;color:#5fd38a;"
    "background:#10241a;border:1px solid #2f5c41;border-radius:999px;padding:6px 10px;"
    "pointer-events:none;opacity:.92';"
    "document.body.appendChild(b);}catch(e){}});</script>"
)


def _index_html() -> str:
    """The real Tacit index.html with the Bonsai marker injected before the
    first bundled script, so window.__TACIT_BONSAI__ is set before app.js runs."""
    page = config.STATIC_DIR / "index.html"
    html = page.read_text(encoding="utf-8")
    anchor = '<script src="/static/transport.js'
    if anchor in html:
        html = html.replace(anchor, _MARKER + anchor, 1)
    elif "</head>" in html:
        html = html.replace("</head>", _MARKER + "</head>", 1)
    else:
        html = _MARKER + html
    return html


def build_app() -> FastAPI:
    app = FastAPI(title="Bonsai edition", docs_url=None, redoc_url=None)

    @app.get("/", response_class=HTMLResponse)
    def index():
        # The full Tacit front-end, marked as the Bonsai edition. Its absolute
        # /static, /api and /ws references load from the parent server, so every
        # panel - sessions, themes, settings, memory, git, MCP - is the real one.
        return HTMLResponse(_index_html(), headers={"Cache-Control": "no-cache"})

    @app.get("/bonsai", include_in_schema=False)
    def bare():
        return RedirectResponse("/bonsai/")

    return app
