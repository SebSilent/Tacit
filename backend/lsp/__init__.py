"""Language servers: the harness's second opinion on the code it just wrote.

Three capabilities, all of them gated on the same two facts - a server is
configured in `~/.tacit/lsp.json`, and `lsp` is switched on:

- the agent's own tools (`lsp_diagnostics`, `lsp_definition`, `lsp_references`,
  `lsp_hover`), offered only when both hold, so an install with no servers pays
  no schemas;
- an edit check: after a write lands, the server's verdict on that file rides
  the tool card as a fact, and never fails the write;
- a turn-stop gate: before a turn that edited files is allowed to call itself
  finished, pending diagnostics settle briefly and reach the model, because a
  turn that ends while the compiler still reports a syntax error it could have
  seen is the failure this whole package exists to close.

Tacit ships no servers. Nothing here runs unless a deployment supplies one.
"""

from . import tools
from .manager import (configured, definition, diagnostics, hover, language_for,
                      references, shutdown_all, status, to_uri, touch, from_uri,
                      path_to_uri)

__all__ = ["tools", "configured", "status", "diagnostics", "definition", "references",
           "hover", "touch", "language_for", "to_uri", "path_to_uri", "from_uri",
           "shutdown_all"]
