"""Image offload: what a fold does with a picture it is about to summarise away.

Three properties, and the tests are arranged around them. The bytes land on disk
and the row names where. The fold still happens when the write cannot - a lost
picture must never become a lost compaction. And a tail image is left alone,
because the model is still looking at it.
"""

import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config  # noqa: E402
from tests.helpers import state_paths  # noqa: E402

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"pixels" * 40).decode()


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

    def stub_summary(self, note="SUMMARY OF THE WORK"):
        orig = agent.engine.chat
        self.seen = []
        agent.engine.chat = lambda msgs, **kw: (
            self.seen.append("\n".join(str(m.get("content") or "") for m in msgs)),
            {"content": note})[1]
        self.addCleanup(setattr, agent.engine, "chat", orig)

    def image_row(self, n=1, mime="image/png", payload=None):
        parts = [{"type": "text", "text": "look at this"}]
        for _ in range(n):
            parts.append({"type": "image_url",
                          "image_url": {"url": f"data:{mime};base64,"
                                               + (payload if payload is not None else PNG)}})
        return {"role": "user", "content": parts}


class TestOffloadImages(Isolated):
    def test_three_images_become_three_files_and_three_references(self):
        rows = [self.image_row(3)]
        count, paths, err = agent.offload_images(rows, "s-1")
        self.assertEqual(count, 3)
        self.assertEqual(err, "")
        self.assertEqual(len(paths), 3)
        parts = rows[0]["content"]
        self.assertEqual(parts[0]["text"], "look at this")
        for part in parts[1:]:
            self.assertEqual(part["type"], "text")
            self.assertIn("image offloaded to", part["text"])
            self.assertIn("image/png", part["text"])
        for rel in paths:
            self.assertTrue((config.HOME / rel).is_file() or Path(rel).is_file(),
                            f"{rel} was named but not written")

    def test_the_bytes_on_disk_are_the_bytes_that_were_sent(self):
        rows = [self.image_row()]
        agent.offload_images(rows, "s-1")
        written = list((config.OFFLOAD_DIR / "s-1").iterdir())
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0].read_bytes(), base64.b64decode(PNG))

    def test_no_base64_survives_the_call(self):
        rows = [self.image_row(2)]
        agent.offload_images(rows, "s-1")
        self.assertNotIn(PNG[:24], str(rows))

    def test_a_remote_url_is_left_alone(self):
        rows = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}}]}]
        count, _paths, err = agent.offload_images(rows, "s-1")
        self.assertEqual(count, 0)
        self.assertEqual(err, "")
        self.assertEqual(rows[0]["content"][0]["type"], "image_url")

    def test_an_undecodable_payload_keeps_its_row_and_says_so(self):
        rows = [self.image_row(payload="!!!not base64!!!")]
        count, _paths, err = agent.offload_images(rows, "s-1")
        self.assertEqual(count, 0)
        self.assertTrue(err)
        self.assertEqual(rows[0]["content"][1]["type"], "image_url")

    def test_an_image_past_the_ceiling_is_not_written(self):
        big = base64.b64encode(b"x" * (agent.OFFLOAD_MAX_BYTES + 10)).decode()
        rows = [self.image_row(payload=big)]
        count, _paths, err = agent.offload_images(rows, "s-1")
        self.assertEqual(count, 0)
        self.assertIn("ceiling", err)
        self.assertEqual(rows[0]["content"][1]["type"], "image_url")

    def test_an_empty_image_says_it_was_empty(self):
        rows = [self.image_row(payload="")]
        count, _paths, err = agent.offload_images(rows, "s-1")
        self.assertEqual(count, 1)
        self.assertIn("it was empty", rows[0]["content"][1]["text"])

    def test_the_extension_follows_the_mime_type(self):
        rows = [self.image_row(mime="image/webp")]
        agent.offload_images(rows, "s-1")
        names = [p.name for p in (config.OFFLOAD_DIR / "s-1").iterdir()]
        self.assertTrue(names[0].endswith(".webp"), names)

    def test_an_unwritable_target_reports_rather_than_raising(self):
        # A file where the folder should be: the fold must survive it.
        config.OFFLOAD_DIR.mkdir(parents=True, exist_ok=True)
        (config.OFFLOAD_DIR / "s-1").write_text("not a folder", encoding="utf-8")
        rows = [self.image_row()]
        count, _paths, err = agent.offload_images(rows, "s-1")
        self.assertEqual(count, 0)
        self.assertTrue(err)
        self.assertEqual(rows[0]["content"][1]["type"], "image_url")


class TestInsideTheFold(Isolated):
    def _transcript(self):
        msgs = [{"role": "system", "content": "standing"},
                {"role": "user", "content": "THE TASK"},
                self.image_row(2)]
        for i in range(12):
            msgs.append({"role": "assistant", "content": f"step {i} " + "w" * 400})
            msgs.append({"role": "tool", "tool_call_id": f"c{i}",
                         "content": "x" * 600})
        msgs.append({"role": "assistant", "content": "the tail"})
        return msgs

    def test_a_fold_offloads_the_images_it_sweeps(self):
        self.stub_summary()
        msgs = self._transcript()
        info = agent.compact_messages(msgs, ref=None, budget_chars=6000, session="s-9")
        self.assertTrue(info)
        self.assertEqual(info.get("offloaded"), 2)
        self.assertEqual(len(list((config.OFFLOAD_DIR / "s-9").iterdir())), 2)

    def test_the_summariser_sees_the_reference_not_a_ghost(self):
        self.stub_summary()
        agent.compact_messages(self._transcript(), budget_chars=6000, session="s-9")
        sent = "\n".join(self.seen)
        self.assertIn("image offloaded to", sent)
        self.assertNotIn(PNG[:24], sent, "base64 must not reach the summariser")

    def test_a_tail_image_is_left_exactly_where_it_is(self):
        self.stub_summary()
        msgs = [{"role": "system", "content": "standing"},
                {"role": "user", "content": "THE TASK"}]
        for i in range(10):
            msgs.append({"role": "assistant", "content": f"step {i} " + "w" * 400})
        # The picture is in the last row, so it belongs to the kept tail.
        msgs.append(self.image_row(1))
        agent.compact_messages(msgs, budget_chars=6000, session="s-9")
        tail = msgs[-1]
        self.assertIsInstance(tail.get("content"), list)
        self.assertEqual(tail["content"][1]["type"], "image_url")
        self.assertFalse((config.OFFLOAD_DIR / "s-9").exists(),
                         "nothing was folded, so nothing moved")

    def test_a_failed_write_does_not_fail_the_compaction(self):
        self.stub_summary()
        config.OFFLOAD_DIR.mkdir(parents=True, exist_ok=True)
        (config.OFFLOAD_DIR / "s-9").write_text("blocked", encoding="utf-8")
        msgs = self._transcript()
        info = agent.compact_messages(msgs, budget_chars=6000, session="s-9")
        self.assertTrue(info, "the fold still happened")
        self.assertTrue(info.get("summary"))
        self.assertEqual(info.get("offloaded"), 0)
        self.assertTrue(info.get("offload_error"))

    def test_the_wire_actually_gets_smaller_by_the_size_of_the_images(self):
        self.stub_summary()
        msgs = self._transcript()
        before = agent.wire_chars(msgs)
        agent.compact_messages(msgs, budget_chars=6000, session="s-9")
        self.assertLess(agent.wire_chars(msgs), before // 2)


class TestRetention(Isolated):
    def test_old_offload_folders_go_and_the_newest_stay(self):
        for i in range(agent.OFFLOAD_KEEP_DIRS + 3):
            d = config.OFFLOAD_DIR / f"s-{i}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "r0-1.png").write_bytes(b"x")
        agent._prune_offloads()
        left = [p.name for p in config.OFFLOAD_DIR.iterdir()]
        self.assertEqual(len(left), agent.OFFLOAD_KEEP_DIRS)

    def test_a_missing_store_is_not_an_error(self):
        self.assertEqual(agent._prune_offloads(), None)


if __name__ == "__main__":
    unittest.main()
