"""Archive installation is a file copy with a manifest check, never an import.

A plugin is executable code, so the dangerous moment is installation itself:
paths that escape the plugin directory, links, enormous expanded sizes, an
accidental import while metadata is listed, or silently replacing existing code.
These fixtures pin those boundaries using real ZIP bytes and a small fake RAR
reader, which keeps the tests offline and independent of a host decoder.
"""

import io
import json
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config, plugin_manager  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


MANIFEST = {"id": "sample_plugin", "name": "Sample", "description": "archive fixture"}


def zip_bytes(entries=None):
    entries = entries if entries is not None else {
        "sample/manifest.json": json.dumps(MANIFEST).encode(),
        "sample/plugin.py": b"VALUE = 'installed'\n",
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return out.getvalue()


class Isolated(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {key: getattr(config, key) for key in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)


class ZipInstallation(Isolated):
    def test_a_nested_plugin_installs_disabled_and_is_listed(self):
        res = plugin_manager.install_archive("sample.zip", zip_bytes())
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["id"], "sample_plugin")
        self.assertFalse(res["enabled"])
        self.assertTrue((config.PLUGINS_USER_DIR / "sample_plugin" / "plugin.py").is_file())
        self.assertFalse(plugin_manager.is_enabled("sample_plugin"))
        row = plugin_manager.get("sample_plugin")
        self.assertEqual(row["name"], "Sample")
        self.assertEqual(row["source"], "user")

    def test_a_flat_archive_is_accepted_too(self):
        data = zip_bytes({"manifest.json": json.dumps(MANIFEST).encode(),
                          "plugin.py": b"VALUE = 1\n"})
        self.assertTrue(plugin_manager.install_archive("flat.zip", data)["ok"])

    def test_install_does_not_import_plugin_code(self):
        marker = self._tmp_path() / "executed"
        data = zip_bytes({"manifest.json": json.dumps(MANIFEST).encode(),
                          "plugin.py": f"from pathlib import Path\nPath({str(marker)!r}).touch()\n".encode()})
        self.assertTrue(plugin_manager.install_archive("sample.zip", data)["ok"])
        self.assertFalse(marker.exists())
        self.assertNotIn("tacit_user_plugin_sample_plugin", sys.modules)

    def _tmp_path(self):
        return Path(self._tmp.name)

    def test_parent_traversal_is_refused(self):
        data = zip_bytes({"../escape.py": b"bad", "plugin.py": b"bad",
                          "manifest.json": json.dumps(MANIFEST).encode()})
        res = plugin_manager.install_archive("evil.zip", data)
        self.assertFalse(res["ok"])
        self.assertIn("unsafe archive path", res["error"])
        self.assertFalse((Path(self._tmp.name) / "escape.py").exists())

    def test_links_are_refused(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("manifest.json", json.dumps(MANIFEST))
            z.writestr("plugin.py", "VALUE = 1\n")
            link = zipfile.ZipInfo("outside")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(link, "../../somewhere")
        res = plugin_manager.install_archive("link.zip", out.getvalue())
        self.assertFalse(res["ok"])
        self.assertIn("links are not allowed", res["error"])

    def test_an_existing_plugin_is_never_replaced(self):
        self.assertTrue(plugin_manager.install_archive("sample.zip", zip_bytes())["ok"])
        replacement = {"id": "sample_plugin", "name": "Replacement",
                       "description": "must not overwrite"}
        res = plugin_manager.install_archive("sample.zip", zip_bytes({
            "manifest.json": json.dumps(replacement).encode(),
            "plugin.py": b"VALUE = 'replacement'\n"}))
        self.assertFalse(res["ok"])
        self.assertIn("already installed", res["error"])
        self.assertEqual((config.PLUGINS_USER_DIR / "sample_plugin" / "plugin.py").read_text(),
                         "VALUE = 'installed'\n")

    def test_the_expanded_size_limit_is_enforced(self):
        old = plugin_manager.ARCHIVE_MAX_UNPACKED_BYTES
        plugin_manager.ARCHIVE_MAX_UNPACKED_BYTES = 10
        self.addCleanup(self._restore_limit, old)
        res = plugin_manager.install_archive("large.zip", zip_bytes())
        self.assertFalse(res["ok"])
        self.assertIn("expands beyond", res["error"])

    def _restore_limit(self, old):
        plugin_manager.ARCHIVE_MAX_UNPACKED_BYTES = old

    def test_an_incomplete_archive_is_refused(self):
        data = zip_bytes({"readme.txt": b"not a plugin"})
        res = plugin_manager.install_archive("bad.zip", data)
        self.assertFalse(res["ok"])
        self.assertIn("manifest.json and plugin.py", res["error"])
        self.assertIsNone(plugin_manager.get("sample_plugin"))

    def test_only_the_supported_suffixes_are_accepted(self):
        self.assertFalse(plugin_manager.install_archive("plugin.tar.gz", b"x")["ok"])
        self.assertFalse(plugin_manager.install_archive("plugin.zip", b"")["ok"])


class _Info:
    def __init__(self, name, data):
        self.filename = name
        self.file_size = len(data)
        self.data = data

    def is_dir(self):
        return False

    def is_file(self):
        return True

    def is_symlink(self):
        return False


class _Rar:
    def __init__(self, path):
        self._rows = [_Info("sample/manifest.json", json.dumps(MANIFEST).encode()),
                      _Info("sample/plugin.py", b"VALUE = 'rar'\n")]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def infolist(self):
        return self._rows

    def open(self, info):
        return io.BytesIO(info.data)


class RarInstallation(Isolated):
    def test_rar_uses_the_same_validated_install_path(self):
        import rarfile
        with patch.object(rarfile, "RarFile", _Rar):
            res = plugin_manager.install_archive("sample.rar", b"not-a-real-rar")
        self.assertTrue(res["ok"], res)
        self.assertEqual((config.PLUGINS_USER_DIR / "sample_plugin" / "plugin.py").read_text(),
                         "VALUE = 'rar'\n")

    def test_a_missing_rar_decoder_gets_an_actionable_error(self):
        import rarfile

        class Missing(_Rar):
            def __init__(self, path):
                raise rarfile.Error("cannot find working tool")

        with patch.object(rarfile, "RarFile", Missing):
            res = plugin_manager.install_archive("sample.rar", b"not-a-real-rar")
        self.assertFalse(res["ok"])
        self.assertIn("install unrar", res["error"])


class TheUploadRoute(Isolated):
    def test_the_browser_can_post_a_raw_archive(self):
        from fastapi.testclient import TestClient
        from backend.main import app

        client = TestClient(app)
        r = client.post("/api/plugins/install", content=zip_bytes(),
                        headers={"X-Tacit-Filename": "sample.zip",
                                 "Content-Type": "application/octet-stream"})
        self.assertEqual(r.status_code, 200, r.text[:300])
        self.assertTrue(r.json()["ok"], r.json())
        self.assertEqual(r.json()["id"], "sample_plugin")
        self.assertFalse(r.json()["enabled"])


if __name__ == "__main__":
    unittest.main()