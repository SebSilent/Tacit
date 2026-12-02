"""P4.1 Anthropic conformance, the offline half.

Four measured behaviors pinned here. Signed thinking blocks come back exactly as
streamed and ride the tool-use continuation, because the API requires the signed
block before the tool_use it precedes. A tool call whose arguments never
finished streaming keeps its raw malformed JSON all the way to the dispatch
boundary, where severed-call detection refuses it; swapping in "{}" is what let a
cut-off call execute with empty arguments. An arguments string that never
arrives at all is severed for any tool whose schema requires arguments, and
keeps working for the rare tool that takes none. A native max_tokens is clamped
to the model's window, so the request truncates the way every other provider's
does instead of failing at the API.
"""

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent  # noqa: E402
from backend import anthropic  # noqa: E402


def _feed(events):
    state = anthropic.StreamState()
    out = []
    for ev in events:
        out.extend(state.feed(ev))
    return state, out


SIGNED = [
    {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
    {"type": "content_block_start", "index": 0,
     "content_block": {"type": "thinking"}},
    {"type": "content_block_delta", "index": 0,
     "delta": {"type": "thinking_delta", "thinking": "I should read first."}},
    {"type": "content_block_delta", "index": 0,
     "delta": {"type": "signature_delta", "signature": "sig-abc"}},
    {"type": "content_block_start", "index": 1,
     "content_block": {"type": "tool_use", "id": "t1", "name": "read_file"}},
    {"type": "content_block_delta", "index": 1,
     "delta": {"type": "input_json_delta", "partial_json": '{"path": "a.py"'}},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
]


class SignedThinking(unittest.TestCase):
    def test_the_signature_is_captured_with_the_text(self):
        state, _out = _feed(SIGNED)
        blocks = state.thinking_blocks()
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "thinking")
        self.assertEqual(blocks[0]["thinking"], "I should read first.")
        self.assertEqual(blocks[0]["signature"], "sig-abc")

    def test_an_unsigned_thinking_block_is_not_replayed(self):
        state, _out = _feed([e for e in SIGNED if "signature_delta" not in str(e)])
        self.assertEqual(state.thinking_blocks(), [])

    def test_redacted_thinking_replays_its_data(self):
        # Anthropic ships a redacted block complete, not as deltas.
        state, _out = _feed([
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "redacted_thinking", "data": "sealed"}}])
        self.assertEqual(state.thinking_blocks(),
                         [{"type": "redacted_thinking", "data": "sealed"}])


class MalformedToolJson(unittest.TestCase):
    def test_the_raw_arguments_string_is_preserved_when_malformed(self):
        # The old swap to "{}" is the bug: severed-call detection then saw a
        # clean empty object and the call executed.
        state, _out = _feed(SIGNED)
        calls = state.tool_calls()
        self.assertEqual(calls[0]["arguments"], '{"path": "a.py"')

    def test_a_complete_arguments_string_round_trips(self):
        state, _out = _feed(SIGNED)
        state.blocks[1]["json"] = '{"path": "a.py"}'
        self.assertEqual(state.tool_calls()[0]["arguments"], '{"path": "a.py"}')


class EmptyArguments(unittest.TestCase):
    def test_empty_args_are_severed_for_a_tool_that_requires_them(self):
        required = {"write_file": ["path", "content"]}
        self.assertIn("c1", agent._severed(
            [{"id": "c1", "name": "write_file", "arguments": ""}], required))
        self.assertIn("c2", agent._severed(
            [{"id": "c2", "name": "write_file", "arguments": "{}"}], required))

    def test_empty_args_still_run_for_a_tool_that_takes_none(self):
        required = {"mcp_list_servers": []}
        good = [{"id": "c1", "name": "mcp_list_servers", "arguments": ""}]
        self.assertNotIn("c1", agent._severed(good, required))

    def test_an_unknown_name_fails_closed(self):
        required = {}
        self.assertIn("c1", agent._severed(
            [{"id": "c1", "name": "who_knows", "arguments": ""}], required))

    def test_malformed_json_is_always_severed(self):
        required = {"mcp_list_servers": []}
        self.assertIn("c1", agent._severed(
            [{"id": "c1", "name": "mcp_list_servers",
              "arguments": '{"half'}], required))


class ReplayThroughAToolUse(unittest.TestCase):
    def test_signed_blocks_ride_before_the_tool_use(self):
        history = [
            {"role": "user", "content": "read a.py"},
            {"role": "assistant", "content": "",
             "thinking_blocks": [{"type": "thinking", "thinking": "Read it.",
                                  "signature": "sig-abc"}],
             "tool_calls": [{"id": "t1", "type": "function",
                             "function": {"name": "read_file",
                                          "arguments": '{"path": "a.py"}'}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "def x(): pass"},
        ]
        system, translated = anthropic.translate(history)
        assistant = next(m for m in translated if m["role"] == "assistant")
        self.assertEqual(assistant["content"][0]["type"], "thinking")
        self.assertEqual(assistant["content"][0]["signature"], "sig-abc")
        self.assertEqual(assistant["content"][1]["type"], "tool_use")

    def test_no_signature_no_block_and_no_invention(self):
        history = [{"role": "user", "content": "go"},
                   {"role": "assistant", "content": "text only answer"}]
        _system, translated = anthropic.translate(history)
        blocks = translated[-1]["content"]
        self.assertEqual([b["type"] for b in blocks], ["text"])


class NativeMaxTokens(unittest.TestCase):
    def _payload(self, max_tokens=None,Thinking=None):
        model = {"model": "claude-opus-5", "contextWindow": 100000,
                 "thinkingValues": ["low", "medium", "high"]}
        return anthropic.payload(model, [{"role": "user", "content": "hi"}],
                                 False, max_tokens=max_tokens,
                                 reasoning_effort=Thinking or "medium", cache=False)

    def test_a_cap_above_the_window_is_clamped(self):
        body = self._payload(max_tokens=500000)
        self.assertLessEqual(body["max_tokens"], 100000 - 1024)

    def test_thinking_stays_inside_the_window(self):
        body = self._payload(max_tokens=500000, Thinking="max")
        self.assertEqual(body["thinking"]["type"], "enabled")
        self.assertLessEqual(body["max_tokens"], 100000 - 1024)

    def test_a_card_without_a_window_is_left_alone(self):
        model = {"model": "claude-x"}
        body = anthropic.payload(model, [{"role": "user", "content": "hi"}],
                                 False, max_tokens=64000, cache=False)
        self.assertEqual(body["max_tokens"], 64000)


class AdaptiveSelection(unittest.TestCase):
    def test_a_model_advertising_adaptive_gets_the_adaptive_switch(self):
        model = {"model": "claude-opus-5", "thinkingValues": ["adaptive"]}
        body = anthropic.payload(model, [{"role": "user", "content": "hi"}],
                                 False, reasoning_effort="medium", cache=False)
        self.assertEqual(body["thinking"], {"type": "adaptive"})
        self.assertNotIn("budget_tokens", body["thinking"])

    def test_budget_models_keep_the_legacy_mapping(self):
        model = {"model": "claude-sonnet-4-5", "thinkingValues": [False, "low", "high"]}
        body = anthropic.payload(model, [{"role": "user", "content": "hi"}],
                                 False, reasoning_effort="high", cache=False)
        self.assertEqual(body["thinking"]["type"], "enabled")
        self.assertIn("budget_tokens", body["thinking"])


if __name__ == "__main__":
    unittest.main()