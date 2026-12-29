"""Skill visibility: available on demand, or hidden except to a named call.

The two skills modes share one door - the `skill(name)` call - and differ in
one thing only: whether the index hands a name to the model without being
asked. A hidden skill must be invisible to every listing the index produces,
counted at most, and still open by its exact name; the refusal a wrong call
produces must not name what the visibility mode exists to conceal.
"""

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, skills  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    """Points every storage path under the user's home at a temporary one."""

    def setUp(self):
        import tempfile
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
        self._skills_dir = config.SKILLS_DIR
        self._skills_dir.mkdir(parents=True, exist_ok=True)

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def _write(self, name: str, text: str):
        p = self._skills_dir / name
        p.write_text(text, encoding="utf-8")
        return p


class TestHiddenFrontmatter(Isolated):
    def test_hidden_is_read_from_the_frontmatter(self):
        self._write("antislop.md",
                    "---\nname: antislop\ndescription: bans slop\nhidden: true\n---\n\n# Anti-slop\n")
        self._write("greet.md",
                    "---\nname: greet\ndescription: says hi\n---\n\n# Greet\n")
        rows = {s["name"]: s["hidden"] for s in skills.load()}
        self.assertTrue(rows["antislop"])
        self.assertFalse(rows["greet"])

    def test_the_flag_accepts_the_honest_variants(self):
        self._write("a.md", "---\nname: a\nhidden: on\n---\nbody\n")
        self._write("b.md", "---\nname: b\nhidden: yes\n---\nbody\n")
        self._write("c.md", "---\nname: c\nhidden: 1\n---\nbody\n")
        self._write("d.md", "---\nname: d\nhidden: no\n---\nbody\n")
        rows = {s["name"]: s["hidden"] for s in skills.load()}
        self.assertEqual(rows, {"a": True, "b": True, "c": True, "d": False})


class TestIndexHides(Isolated):
    def test_a_hidden_skill_is_nowhere_in_the_listing(self):
        self._write("greet.md", "---\nname: greet\ndescription: says hi\n---\n\nhi\n")
        self._write("antislop.md",
                    "---\nname: antislop\ndescription: bans slop\nhidden: true\n---\n\nspeak clean\n")
        index = skills.index()
        self.assertIn("greet", index)
        self.assertNotIn("antislop", index)
        # A count, never a name: the model learns the family exists.
        self.assertIn("1 hidden", index)

    def test_hidden_only_skills_still_announce_the_rule(self):
        self._write("only-hidden.md",
                    "---\nname: only-hidden\ndescription: quiet\nhidden: true\n---\n\nshh\n")
        index = skills.index()
        self.assertIn("hidden", index)
        self.assertNotIn("only-hidden", index)
        self.assertIn("skills available on demand", index.lower())

    def test_no_hidden_skills_costs_nothing(self):
        self._write("greet.md", "---\nname: greet\ndescription: says hi\n---\n\nhi\n")
        self.assertNotIn("hidden", skills.index())

    def test_no_skills_at_all_stays_empty(self):
        self.assertEqual(skills.index(), "")

    def test_hidden_knowledge_rows_hide_the_same_way(self):
        (config.KNOWLEDGE_DIR).mkdir(parents=True, exist_ok=True)
        (config.KNOWLEDGE_DIR / "secret-ops.md").write_text(
            "---\nname: secret-ops\ndescription: internal\nhidden: true\n---\n\nnotes\n")
        self._write("greet.md", "---\nname: greet\ndescription: says hi\n---\n\nhi\n")
        index = skills.index()
        self.assertIn("greet", index)
        self.assertNotIn("secret-ops", index)


class TestReadDoor(Isolated):
    def test_a_hidden_skill_opens_by_its_exact_name(self):
        self._write("antislop.md",
                    "---\nname: antislop\ndescription: bans slop\nhidden: true\n---\n\nspeak clean\n")
        self.assertEqual(skills.read("antislop"), "speak clean")

    def test_the_error_listing_names_visible_skills_only(self):
        self._write("greet.md", "---\nname: greet\ndescription: says hi\n---\n\nhi\n")
        self._write("antislop.md",
                    "---\nname: antislop\ndescription: bans slop\nhidden: true\n---\n\nshh\n")
        out = skills.read("missing")
        self.assertIn("no skill named 'missing'", out)
        self.assertIn("greet", out)
        self.assertNotIn("antislop", out)


class TestVisibilitySwitch(Isolated):
    def test_set_hidden_rewrites_the_file_in_place(self):
        path = self._write("antislop.md",
                           "---\nname: antislop\ndescription: bans slop\n---\n\nspeak clean\n")
        res = skills.set_hidden("antislop", True)
        self.assertTrue(res["ok"])
        self.assertIn("hidden: true", path.read_text())
        self.assertIn("speak clean", path.read_text())
        self.assertTrue(next(s for s in skills.load() if s["name"] == "antislop")["hidden"])

    def test_flipping_back_preserves_the_name_and_body(self):
        path = self._write("antislop.md",
                           "---\nname: antislop\ndescription: bans slop\nhidden: true\n---\n\nspeak clean\n")
        res = skills.set_hidden("antislop", False)
        self.assertTrue(res["ok"])
        text = path.read_text()
        self.assertNotIn("hidden: true", text)
        self.assertIn("name: antislop", text)
        self.assertIn("bans slop", text)
        self.assertIn("speak clean", text)
        self.assertEqual(skills.read("antislop"), "speak clean")

    def test_a_frontmatter_less_file_round_trips(self):
        path = self._write("plain.md", "# Plain\nbody line\n")
        self.assertTrue(skills.set_hidden("plain", True)["ok"])
        self.assertIn("hidden: true", path.read_text())
        self.assertIn("name: plain", path.read_text())
        self.assertTrue(skills.set_hidden("plain", False)["ok"])
        self.assertIn("# Plain", path.read_text())
        self.assertNotIn("hidden: true", path.read_text())

    def test_hiding_an_already_visible_file_is_no_churn(self):
        path = self._write("greet.md", "---\nname: greet\ndescription: says hi\n---\n\nhi\n")
        before = path.read_text()
        self.assertTrue(skills.set_hidden("greet", False)["ok"])
        self.assertEqual(before, path.read_text())

    def test_an_unknown_name_is_an_error(self):
        self.assertFalse(skills.set_hidden("ghost", True)["ok"])


class TestInstall(Isolated):
    def test_create_writes_the_hidden_flag_into_the_file_it_writes(self):
        res = skills.create("antislop", "ban the slop", "how to speak", hidden=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["hidden"], True)
        text = Path(res["path"]).read_text(encoding="utf-8")
        self.assertIn("name: antislop", text)
        self.assertIn("description: how to speak", text)
        self.assertIn("hidden: true", text)
        self.assertTrue(next(s for s in skills.load() if s["name"] == "antislop")["hidden"])
        self.assertNotIn("antislop", skills.index())

    def test_create_with_no_flag_stays_visible(self):
        res = skills.create("greet", "wave", "friendly")
        self.assertFalse(res["hidden"])
        self.assertIn("greet", skills.index())


class TestAgentSurface(unittest.TestCase):
    """The model's own awareness: the schema says hidden skills exist, so the
    index being empty is never evidence that a named skill is missing."""

    def test_the_skill_schema_names_the_hidden_mode(self):
        schema = next(t for t in __import__("backend.agent", fromlist=["agent"])
                      .TOOLS if t["function"]["name"] == "skill")
        d = schema["function"]["description"]
        self.assertIn("hidden", d.lower())
        self.assertIn("skill(name) with exactly that name", d)

    def test_the_schema_names_the_install_path(self):
        schema = next(t for t in __import__("backend.agent", fromlist=["agent"])
                      .TOOLS if t["function"]["name"] == "skill")
        d = schema["function"]["description"]
        self.assertIn("hidden: true", d)
        self.assertIn("~/.tacit/skills/", d)


class TestApiRows(unittest.TestCase):
    """The panel reads one list; visibility rides each row."""

    def test_rows_carry_the_hidden_flag(self):
        import asyncio
        from backend.routers import api
        orig = skills.load
        skills.load = lambda: [
            {"name": "fmt", "description": "formatting", "path": "/s/fmt.md",
             "body": "# Steps", "kind": "skill", "tokens": 5, "hidden": True},
            {"name": "posix", "description": "shell notes", "path": "/k/posix.md",
             "body": "# posix", "kind": "knowledge", "tokens": 3, "hidden": False},
        ]
        try:
            d = asyncio.run(api.skills_list())
        finally:
            skills.load = orig
        flags = {s["name"]: s["hidden"] for s in d["skills"]}
        self.assertEqual(flags, {"fmt": True, "posix": False})


class TestLearningApprovalStaysVisible(Isolated):
    """A proposal the person approves becomes an available skill, never a
    hidden one: the agent suggested it for a task everyone could see."""

    def setUp(self):
        super().setUp()
        from backend import providers
        for key in ("CAPABILITIES_FILE", "LEARNING_FILE", "MEMORY_DB", "PREFS_FILE"):
            setattr(config, key, config.HOME / Path(getattr(config, key)).name)
        providers.save({"learning": {"mode": "propose"}})

    def test_approved_skill_is_listed(self):
        from backend import learning
        art = learning.propose("skill", "deploy-steps", "1 build 2 ship")["artifact"]
        res = learning.approve(art["id"])
        self.assertTrue(res["wrote"].startswith("skill:"))
        self.assertIn("deploy-steps", skills.index())
        rows = {s["name"]: s for s in skills.load()}
        self.assertFalse(rows["deploy-steps"]["hidden"])
