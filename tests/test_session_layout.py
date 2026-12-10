"""The sidebar is an explorer: folders, a manual order, and a drag that files.

Recency is a good default and a bad filing system. Twenty sessions from three
unrelated jobs interleave by last touch, so the one you want is wherever the last
turn happened to leave it. The layout is the person's own arrangement, and the
claims that matter are the ones that could quietly lose work:

  * it is an OVERLAY. A session with no entry still shows, so one started in another
    window is never hidden by a layout that has not heard of it;
  * it cannot delete a session or touch a transcript. Removing a folder files its
    contents back out;
  * a malformed or hostile document is cleaned, not obeyed: cycles break, orphans
    return to the top level, a too-deep chain is flattened, duplicates collapse;
  * folders and sessions share ONE order per parent, because an explorer lets a file
    sit above a folder and two separate sequences cannot express that position;
  * the client draws what the server kept, so a reparented move is visible rather
    than assumed.

No test here reaches a network or a real model.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config, store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "static" / "app.js"
INDEX_HTML = ROOT / "static" / "index.html"
STYLE_CSS = ROOT / "static" / "style.css"


class IsolatedStore(unittest.TestCase):
    """A throwaway home, so nothing here reads or writes real sessions."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {key: getattr(config, key) for key in self._keys}
        self._home = config.HOME
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._restore)

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def _session(self, sid, title=None):
        rec = store.create(title=title or sid, sid=sid, project="/tmp/none")
        rec["messages"] = [{"role": "user", "content": "hello", "ts": 1700000000}]
        store.save(rec)
        return rec


def _depths(doc):
    folders = {f["id"]: f for f in doc["folders"]}
    out = {}
    for fid in folders:
        seen, cur, n = set(), fid, 0
        while cur is not None and cur not in seen:
            seen.add(cur)
            n += 1
            cur = folders[cur]["parent"] if cur in folders else None
        out[fid] = n
    return out


class TheLayoutDocument(IsolatedStore):
    def test_a_home_with_no_layout_has_an_empty_one(self):
        self.assertEqual(store.layout(), {"version": 1, "folders": [], "items": []})

    def test_a_malformed_file_does_not_raise(self):
        path = config.SESSIONS_DIR / "layout.json"
        for junk in ([], "nonsense", None, {"folders": "x", "items": 7},
                     {"folders": [None, 3, {}], "items": [None, {}]}):
            config.write_json(path, junk)
            doc = store.layout()
            self.assertIsInstance(doc["folders"], list)
            self.assertIsInstance(doc["items"], list)

    def test_folders_and_order_round_trip(self):
        self._session("s1")
        doc = {"folders": [{"id": "f1", "name": "Game RE", "parent": None, "pos": 0}],
               "items": [{"id": "s1", "parent": "f1", "pos": 0}]}
        store.save_layout(doc)
        got = store.layout()
        self.assertEqual(got["folders"][0]["name"], "Game RE")
        self.assertEqual(got["items"][0]["parent"], "f1")

    def test_positions_are_dense_and_shared_across_kinds(self):
        # A session above a folder is a position an explorer must be able to hold.
        doc = {"folders": [{"id": "F", "name": "F", "parent": None, "pos": 5}],
               "items": [{"id": "s1", "parent": None, "pos": 0},
                         {"id": "s2", "parent": None, "pos": 9}]}
        got = store.save_layout(doc)
        root = sorted([("folder", f["id"], f["pos"]) for f in got["folders"]]
                      + [("session", i["id"], i["pos"]) for i in got["items"]],
                      key=lambda t: t[2])
        self.assertEqual([r[1] for r in root], ["s1", "F", "s2"])
        self.assertEqual([r[2] for r in root], [0, 1, 2])

    def test_an_orphan_parent_returns_to_the_top_level(self):
        doc = {"folders": [{"id": "f1", "name": "A", "parent": "ghost", "pos": 0}],
               "items": [{"id": "s1", "parent": "ghost", "pos": 0}]}
        got = store.save_layout(doc)
        self.assertIsNone(got["folders"][0]["parent"])
        self.assertIsNone(got["items"][0]["parent"])

    def test_a_cycle_is_broken(self):
        doc = {"folders": [{"id": "a", "name": "A", "parent": "b", "pos": 0},
                           {"id": "b", "name": "B", "parent": "a", "pos": 0}]}
        got = store.save_layout(doc)
        self.assertTrue(all(d <= 2 for d in _depths(got).values()), _depths(got))
        self.assertTrue(any(f["parent"] is None for f in got["folders"]))

    def test_a_chain_past_the_depth_cap_is_flattened(self):
        doc = {"folders": [{"id": f"f{n}", "name": str(n),
                            "parent": f"f{n - 1}" if n else None, "pos": 0}
                           for n in range(12)]}
        got = store.save_layout(doc)
        self.assertTrue(all(d <= store.LAYOUT_DEPTH_MAX for d in _depths(got).values()),
                        _depths(got))
        self.assertEqual(len(got["folders"]), 12, "flattening must not lose a folder")

    def test_duplicate_ids_keep_one(self):
        doc = {"folders": [{"id": "f", "name": "first", "pos": 0},
                           {"id": "f", "name": "second", "pos": 1}],
               "items": [{"id": "s", "parent": None, "pos": 0},
                         {"id": "s", "parent": None, "pos": 1}]}
        got = store.save_layout(doc)
        self.assertEqual(len(got["folders"]), 1)
        self.assertEqual(got["folders"][0]["name"], "first")
        self.assertEqual(len(got["items"]), 1)

    def test_a_deleted_session_is_dropped_from_the_layout(self):
        self._session("gone")
        store.save_layout({"items": [{"id": "gone", "parent": None, "pos": 0}]})
        store.remove("gone")
        self.assertEqual(store.layout()["items"], [])

    def test_names_are_trimmed_and_bounded(self):
        doc = {"folders": [{"id": "a", "name": "   ", "pos": 0},
                           {"id": "b", "name": "  x  ", "pos": 1},
                           {"id": "c", "name": "y" * 500, "pos": 2}]}
        got = store.save_layout(doc)
        names = {f["id"]: f["name"] for f in got["folders"]}
        self.assertEqual(names["a"], "Folder")
        self.assertEqual(names["b"], "x")
        self.assertEqual(len(names["c"]), store.LAYOUT_NAME_MAX)

    def test_saving_a_layout_touches_no_transcript(self):
        rec = self._session("s1")
        before = json.dumps(store.get("s1"), sort_keys=True)
        store.save_layout({"folders": [{"id": "f", "name": "F", "pos": 0}],
                           "items": [{"id": "s1", "parent": "f", "pos": 0}]})
        self.assertEqual(json.dumps(store.get("s1"), sort_keys=True), before)
        self.assertEqual(rec["messages"][0]["content"], "hello")

    def test_an_unfiled_session_is_still_listed(self):
        self._session("s1")
        self._session("s2")
        store.save_layout({"items": [{"id": "s1", "parent": None, "pos": 0}]})
        ids = [r["id"] for r in store.registry()["sessions"]]
        self.assertIn("s2", ids, "a layout must never hide a session it has not heard of")


class TheLayoutRoutes(IsolatedStore):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from backend.main import app
        self.client = TestClient(app)

    def test_get_is_a_route_and_not_a_session_id(self):
        r = self.client.get("/api/sessions/layout")
        self.assertEqual(r.status_code, 200)
        self.assertIn("folders", r.json())

    def test_put_then_get_round_trips(self):
        self._session("s1")
        doc = {"folders": [{"id": "f1", "name": "Work", "parent": None, "pos": 0}],
               "items": [{"id": "s1", "parent": "f1", "pos": 0}]}
        put = self.client.put("/api/sessions/layout", json=doc)
        self.assertEqual(put.status_code, 200)
        got = self.client.get("/api/sessions/layout").json()
        self.assertEqual(got["items"][0]["parent"], "f1")
        self.assertEqual(got["folders"][0]["name"], "Work")

    def test_put_returns_what_was_kept_not_what_was_sent(self):
        # The client redraws from this, so a reparented move is visible rather than
        # assumed to have stuck.
        doc = {"folders": [{"id": "a", "name": "A", "parent": "b", "pos": 0},
                           {"id": "b", "name": "B", "parent": "a", "pos": 0}]}
        got = self.client.put("/api/sessions/layout", json=doc).json()
        self.assertTrue(any(f["parent"] is None for f in got["folders"]))

    def test_a_junk_body_is_cleaned_and_not_a_500(self):
        for junk in ([], "x", None, {"folders": [None]}):
            r = self.client.put("/api/sessions/layout", json=junk)
            self.assertEqual(r.status_code, 200, r.text[:120])
            self.assertIsInstance(r.json()["folders"], list)


class TheSidebarIsAnExplorer(unittest.TestCase):
    """The client half, pinned where a regression would be silent."""

    def setUp(self):
        self.js = APP_JS.read_text(encoding="utf-8")
        self.html = INDEX_HTML.read_text(encoding="utf-8")
        self.css = STYLE_CSS.read_text(encoding="utf-8")

    def test_folders_and_sessions_share_one_sibling_sequence(self):
        self.assertIn("function childrenOf(pid)", self.js)
        self.assertIn("out.push({ kind: 'folder', node: f })", self.js)
        self.assertIn("out.push({ kind: 'session', node: i })", self.js)

    def test_a_folder_offers_three_zones_and_a_session_two(self):
        self.assertIn("y < 0.25 ? 'before' : y > 0.75 ? 'after' : 'into'", self.js)
        self.assertIn("return y < 0.5 ? 'before' : 'after';", self.js)
        for zone in ("drop-before", "drop-after", "drop-into"):
            self.assertIn("." + zone, self.css)

    def test_deleting_a_folder_moves_its_contents_out(self):
        self.assertIn("c.node.parent = par;", self.js)
        self.assertIn("Folder removed", self.js)
        self.assertNotIn("deleteSession(f.id)", self.js)

    def test_the_first_drag_adopts_the_order_already_on_screen(self):
        self.assertIn("function materialiseLayout()", self.js)
        self.assertIn("materialiseLayout();", self.js)

    def test_a_folder_cannot_be_dropped_into_its_own_subtree(self):
        self.assertIn("function isInside(folderId, ancestorId)", self.js)
        self.assertIn("A folder cannot go inside itself", self.js)

    def test_unfiled_sessions_are_drawn_first(self):
        self.assertIn("if (!placed.has(s.id)) drawSession(s, sessionListEl);", self.js)

    def test_the_new_folder_control_exists_and_is_wired(self):
        self.assertIn('id="newFolderBtn"', self.html)
        self.assertIn("newFolderBtn.addEventListener('click'", self.js)
        self.assertIn("function newFolder(parent)", self.js)

    def test_children_are_nested_under_a_guide_line(self):
        # An explorer, not a flat list with a guessed indent: an open folder's
        # children go inside a container that carries the indentation and the rule.
        self.assertIn("box.className = 's-kids'", self.js)
        self.assertIn("drawSession(s, box)", self.js)
        self.assertIn(".s-kids", self.css)
        self.assertIn("border-left", self.css.split(".s-kids")[1][:200])

    def test_the_arrangement_is_persisted_and_mirrored(self):
        self.assertIn("'/api/sessions/layout'", self.js)
        self.assertIn("method: 'PUT'", self.js)
        self.assertIn("tacit.layout", self.js)

    def test_the_assets_are_cache_busted(self):
        import re
        versions = dict(re.findall(r"(app\.js|style\.css)\?v=(\d+)", self.html))
        self.assertGreaterEqual(int(versions["app.js"]), 51)
        self.assertGreaterEqual(int(versions["style.css"]), 45)


class ARenameSurvivesTheList(unittest.TestCase):
    """Two bugs that made folders unnameable.

    A rename commits on blur, and rebuilding the list removes the input - which
    fires blur, which commits whatever is in the box. The debounced save answered
    about a third of a second after the folder was created, so the default name was
    accepted before a person could type. And a folder's own click handler rebuilds
    its row, so a listener on the title node was gone before the second click of a
    double-click could land.
    """

    def setUp(self):
        self.js = APP_JS.read_text(encoding="utf-8")

    def test_a_live_rename_owns_the_list(self):
        self.assertIn("let renameInput = null;", self.js)
        self.assertIn("renameInput = input;", self.js)
        self.assertIn("renameInput = null;", self.js)
        self.assertIn("if (renameInput.isConnected) return;", self.js)

    def test_the_guard_clears_itself_if_the_box_vanishes(self):
        # Otherwise a detached input that never fired blur would freeze the list
        # for the rest of the session.
        self.assertIn("if (renameInput) {", self.js)
        self.assertIn("renameInput = null;\n  }", self.js)

    def test_the_folder_double_click_is_delegated(self):
        self.assertIn("sessionListEl.addEventListener('dblclick'", self.js)
        self.assertIn(".session-item[data-folder]", self.js)
        self.assertIn("renameFolder(f.id, v)", self.js)

    def test_the_second_click_of_a_double_click_does_not_toggle(self):
        self.assertIn("if (e.detail > 1) return;", self.js)

    def test_no_folder_listener_lives_on_a_rebuilt_node(self):
        self.assertNotIn("titleEl.addEventListener('dblclick', e => {\n      e.stopPropagation();\n      inlineRename(titleEl, f.name", self.js)


if __name__ == "__main__":
    unittest.main()
