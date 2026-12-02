"""P3.3: a guidance card may only name capabilities the tool's schema really has.

Two measured failures this pins. The glob_files card told the model to "pass a
base path", a parameter the schema never had; a model that obeyed spent a round
hunting for the argument and then fell back to the shell. The browser card
described a paginating "cursor" that no browser action implements. Each is an
instruction the harness hands out about its own tools, so the agreement is
testable without a model.
"""

import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, guidance  # noqa: E402


def _schema(name):
    for tool in agent.TOOLS:
        if tool["function"]["name"] == name:
            return tool["function"]
    return None


def _props(name):
    fn = _schema(name)
    return set((fn.get("parameters") or {}).get("properties") or {})


class GlobCardMatchesItsSchema(unittest.TestCase):
    def test_the_card_tells_the_truth_about_pattern(self):
        self.assertIn("pattern", _props("glob_files"))
        self.assertNotIn("base_path", _props("glob_files"))
        card = guidance.CARDS["glob_files"]
        self.assertIn("pattern", card)
        self.assertNotIn("base path", card.lower(),
                         "the schema has no base-path argument; the card must name "
                         "the one the model can actually pass")

    def test_shell_overlap_alts_name_a_real_invocation_shape(self):
        for why, (tool, alt) in guidance.SHELL_OVERLAP.items():
            self.assertTrue(alt, why)
            # The alternation must advertise the tool it routes to, so the card
            # the model reads agrees with the dispatch table next to it.
            self.assertIn(tool, alt, why)


class BrowserCardMatchesItsActions(unittest.TestCase):
    def test_no_cursor_that_nobody_implements(self):
        card = guidance.CARDS["browser"]
        self.assertNotIn("cursor", card.lower())
        self.assertNotIn("advance", card.lower())

    def test_card_and_schema_agree_on_actions(self):
        fn = _schema("browser")
        card = guidance.CARDS["browser"]
        for action in ("open", "text", "links", "click", "type", "screenshot", "close"):
            self.assertIn(action, fn["description"])
            if action in ("text", "links"):
                self.assertIn(action, card)


class EveryCardNamesOnlyRealParameters(unittest.TestCase):
    """A card that borrows another tool's parameter name is describing a tool it is not on."""

    ALL_PROPS = {}
    CARD_TOOLS = {}

    @classmethod
    def setUpClass(cls):
        cls.ALL_PROPS = {t["function"]["name"]: _props(t["function"]["name"])
                         for t in agent.TOOLS}
        # CARDS is keyed by tool name; failure guidance for a tool must speak
        # that tool's schema.
        for name in guidance.CARDS:
            cls.CARD_TOOLS[name] = name

    def test_a_parameter_word_in_a_card_belongs_to_that_tool(self):
        # Snake_case words are the vocabulary parameters and tools use. The
        # failure class this pins: a card describes another tool's parameter as
        # if the current tool accepted it (the old "base path" for glob_files).
        # Short English words that happen to be parameter names ("name", "path")
        # are allowed — prose may use them in their ordinary meaning.
        GENERIC = {"name", "text", "path", "id", "note", "kind", "action", "full", "find"}
        word = re.compile(r"\b([a-z][a-z_]{2,})\b")
        for tool_name, card in guidance.CARDS.items():
            if tool_name not in self.ALL_PROPS:
                continue
            owned = _props(tool_name)
            for match in word.finditer(card):
                token = match.group(1)
                if token == tool_name or token in owned or token in GENERIC:
                    continue
                borrowers = sorted(name for name, props in self.ALL_PROPS.items()
                                   if token in props and name != tool_name)
                if borrowers:
                    self.fail(f"guidance card for {tool_name} names '{token}', which "
                              f"is only a parameter of {borrowers}, of {tool_name}: {card[:160]}")


if __name__ == "__main__":
    unittest.main()