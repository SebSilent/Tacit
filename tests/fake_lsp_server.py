"""A minimal stdio language server for the tests. No dependencies, no install.

It speaks just enough of the protocol to exercise every path this harness uses:
the initialize handshake, didOpen/didChange, pushed diagnostics, definition,
references, hover, and shutdown/exit.

The rules it judges by are deliberately dumb and visible from the test:

- a line containing `BROKEN` produces one error diagnostic at that line;
- a line containing `WARN` produces one warning;
- any other document gets an empty diagnostics list, which is a *verdict*
  (clean), not the silence the harness must never read as a pass;
- a document whose text contains `QUIET` gets no push at all, so a test can
  prove the harness reports silence as silence.

Set FAKE_LSP_EXIT=1 to have it die after initialize (the dead-server path), and
FAKE_LSP_DELAY=0.4 to answer slowly (the timeout path).
"""

import json
import os
import sys
import time


def write(obj):
    body = json.dumps(obj).encode("utf-8")
    sys.stdout.buffer.write(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n")
    sys.stdout.buffer.write(body)
    sys.stdout.buffer.flush()


def send(msg):
    write({"jsonrpc": "2.0", **msg})


def result(rid, res):
    send({"id": rid, "result": res})


def read():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.decode().lower().strip()] = v.decode().strip()
    n = int(headers.get("content-length", "0"))
    if n <= 0:
        return None
    return json.loads(sys.stdin.buffer.read(n).decode("utf-8", "replace"))


def diagnostics_for(text):
    if "QUIET" in text:
        return None
    items = []
    for i, line in enumerate(text.splitlines()):
        if "BROKEN" in line:
            items.append({"range": {"start": {"line": i, "character": 0},
                                    "end": {"line": i, "character": max(1, len(line))}},
                          "severity": 1, "message": "unexpected token 'BROKEN'",
                          "source": "fakelsp"})
        elif "WARN" in line:
            items.append({"range": {"start": {"line": i, "character": 0},
                                    "end": {"line": i, "character": 1}},
                          "severity": 2, "message": "unused name", "source": "fakelsp"})
    return items


def publish(uri, text):
    diags = diagnostics_for(text)
    if diags is None:
        return
    send({"method": "textDocument/publishDiagnostics",
          "params": {"uri": uri, "diagnostics": diags}})


def main():
    docs = {}
    while True:
        msg = read()
        if msg is None:
            return
        method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            result(rid, {"capabilities": {"definitionProvider": True,
                                          "referencesProvider": True,
                                          "hoverProvider": True,
                                          "textDocumentSync": 1}})
            if os.environ.get("FAKE_LSP_EXIT") == "1":
                return
            continue
        if method == "initialized":
            continue
        if method in ("shutdown", "exit"):
            if rid is not None:
                result(rid, None)
            if method == "exit":
                return
            continue
        if method == "textDocument/didOpen":
            td = params.get("textDocument") or {}
            docs[td.get("uri")] = td.get("text") or ""
            if os.environ.get("FAKE_LSP_DELAY"):
                time.sleep(float(os.environ["FAKE_LSP_DELAY"]))
            publish(td.get("uri"), docs.get(td.get("uri"), ""))
            continue
        if method == "textDocument/didChange":
            uri = (params.get("textDocument") or {}).get("uri")
            changes = params.get("contentChanges") or [{}]
            docs[uri] = changes[-1].get("text") or ""
            publish(uri, docs[uri])
            continue
        if method == "textDocument/definition":
            result(rid, {"uri": params.get("textDocument", {}).get("uri"),
                         "range": {"start": {"line": 3, "character": 7},
                                   "end": {"line": 3, "character": 12}}})
            continue
        if method == "textDocument/references":
            uri = params.get("textDocument", {}).get("uri")
            result(rid, [{"uri": uri, "range": {"start": {"line": 1, "character": 0},
                                                "end": {"line": 1, "character": 4}}},
                         {"uri": uri, "range": {"start": {"line": 9, "character": 2},
                                                "end": {"line": 9, "character": 6}}}])
            continue
        if method == "textDocument/hover":
            result(rid, {"contents": {"kind": "plaintext", "value": "def example() -> int"}})
            continue
        if rid is not None:
            send({"id": rid, "error": {"code": -32601, "message": f"no such method {method}"}})


if __name__ == "__main__":
    main()
