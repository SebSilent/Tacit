"""The published provider and model numbers, and what they must never override.

The bug this pins: a model added by name entered the registry with a zero
context window and no thinking capability, so the compactor planned against a
window it did not know and the picker offered nothing but "default". The fix is
a generated snapshot of models.dev plus a lookup that fills only blanks.

The precedence tests matter more than the data tests: a catalog that overwrites
a provider-reported window, or a measured thinking ladder, would be a different
bug wearing the fix's clothes.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config, model_catalog  # noqa: E402


class TheCatalogItself(unittest.TestCase):
    def test_the_mainstream_endpoints_are_present(self):
        for pid in ("openai", "anthropic", "google", "deepseek", "openrouter",
                    "groq", "mistral", "xai", "togetherai", "cerebras",
                    "moonshotai", "zai", "perplexity", "cohere", "deepinfra",
                    "ollama_cloud", "ollama"):
            self.assertIn(pid, model_catalog.PROVIDERS, pid)

    def test_every_provider_states_an_endpoint_and_a_wire(self):
        for pid, spec in model_catalog.PROVIDERS.items():
            self.assertTrue(spec.get("name"), pid)
            self.assertTrue(spec.get("baseUrl"), pid)
            self.assertEqual(spec.get("api"), "openai-completions", pid)

    def test_every_model_has_a_window_and_an_output_limit(self):
        rows = model_catalog.all_models()
        self.assertGreater(len(rows), 500)
        for m in rows:
            self.assertTrue(m.get("id"), m)
            self.assertTrue(m.get("name"), m)
            self.assertGreater(m.get("contextWindow") or 0, 0, m)
            self.assertGreater(m.get("maxTokens") or 0, 0, m)

    def test_the_snapshot_names_its_source_and_date(self):
        # A number is only as good as the day it was copied; the file says when.
        self.assertEqual(model_catalog.SOURCE, "models.dev")
        self.assertTrue(model_catalog.FETCHED)
        self.assertTrue(model_catalog.CATALOG_URL.startswith("https://models.dev"))


class MatchingAModelId(unittest.TestCase):
    def test_an_exact_id_resolves(self):
        hit = model_catalog.find("openai", "gpt-5")
        self.assertEqual(hit["contextWindow"], 400000)

    def test_a_dated_snapshot_resolves_to_its_family(self):
        hit = model_catalog.find("anthropic", "claude-sonnet-4-5-20250929")
        self.assertIsNotNone(hit)
        self.assertGreater(hit["contextWindow"], 0)

    def test_an_ollama_tag_resolves_to_its_family(self):
        # A local pull has no vendor prefix; the tail of a catalog id still
        # answers it, e.g. gpt-oss:120b against the bare gpt-oss-120b rows.
        hit = model_catalog.find("ollama", "gpt-oss:120b")
        self.assertIsNotNone(hit)
        self.assertGreater(hit["contextWindow"], 0)

    def test_an_aggregator_vendored_id_finds_the_vendor_entry(self):
        # OpenRouter spells it anthropic/claude-sonnet-4.5; Anthropic's own row
        # is claude-sonnet-4-5. The tail has to match across the separator.
        hit = model_catalog.find("openrouter", "anthropic/claude-opus-5")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["contextWindow"], 1000000)

    def test_an_unknown_model_is_none(self):
        self.assertIsNone(model_catalog.find("openai", "no-such-model-xyz"))
        self.assertIsNone(model_catalog.find("no-such-provider", "gpt-5"))


class WhatTheCatalogSupplies(unittest.TestCase):
    def test_defaults_carry_the_numbers_and_the_published_ladder(self):
        d = model_catalog.defaults_for("openai", "gpt-6-sol")
        self.assertEqual(d["contextWindow"], 1050000)
        self.assertTrue(d["reasoning"])
        self.assertIn("thinkingValues", d)
        self.assertEqual(d["thinkingSource"], model_catalog.CATALOG_SOURCE)

    def test_enrich_fills_a_blank_row(self):
        row = model_catalog.enrich("openai", {"id": "gpt-6-sol", "name": "gpt-6-sol"})
        self.assertGreater(row["contextWindow"], 0)
        self.assertTrue(row["reasoning"])
        self.assertTrue(row["thinkingValues"])

    def test_enrich_leaves_a_stated_window_alone(self):
        row = model_catalog.enrich(
            "openai", {"id": "gpt-6-sol", "contextWindow": 12345, "maxTokens": 678})
        self.assertEqual(row["contextWindow"], 12345)
        self.assertEqual(row["maxTokens"], 678)

    def test_enrich_does_not_lower_a_reasoning_flag_that_carries_numbers(self):
        row = model_catalog.enrich(
            "openai", {"id": "gpt-6-sol", "contextWindow": 1000, "maxTokens": 100,
                       "reasoning": False})
        self.assertFalse(row["reasoning"])

    def test_a_blank_form_row_may_gain_reasoning_from_the_catalog(self):
        # The add form's checkbox is ticked by default, so false here means
        # "untouched", not "measured off".
        row = model_catalog.enrich(
            "openai", {"id": "gpt-6-sol", "contextWindow": 0, "maxTokens": 0,
                       "reasoning": False})
        self.assertTrue(row["reasoning"])

    def test_a_saved_ladder_beats_the_published_one(self):
        row = model_catalog.enrich(
            "openai", {"id": "gpt-6-sol", "thinkingValues": [True],
                       "thinkingSource": "probe"})
        self.assertEqual(row["thinkingValues"], [True])
        self.assertEqual(row["thinkingSource"], "probe")

    def test_add_defaults_builds_a_complete_row(self):
        row = model_catalog.add_defaults("anthropic", "claude-opus-5")
        self.assertEqual(row["id"], "claude-opus-5")
        self.assertTrue(row["name"])
        self.assertGreater(row["contextWindow"], 0)
        self.assertTrue(row["reasoning"])


class TheRegistryFallsBackToTheCatalog(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig = config.MODELS_FILE
        self.addCleanup(self._restore)
        config.MODELS_FILE = Path(self._tmp.name) / "models.json"
        config.MODELS_FILE.write_text(json.dumps({
            "default": "openai/gpt-6-sol",
            "providers": {"openai": {
                "baseUrl": "https://api.openai.com/v1", "apiKey": "",
                "models": [{"id": "gpt-6-sol", "name": "gpt-6-sol",
                            "reasoning": False, "contextWindow": 0,
                            "maxTokens": 0}]}},
        }), encoding="utf-8")

    def _restore(self):
        config.MODELS_FILE = self._orig

    def test_resolve_model_fills_a_bare_registry_row(self):
        m = config.resolve_model("openai/gpt-6-sol")
        self.assertEqual(m["contextWindow"], 1050000)
        self.assertTrue(m["reasoning"])
        self.assertEqual(m["thinkingSource"], model_catalog.CATALOG_SOURCE)

    def test_model_list_shows_the_catalog_window(self):
        row = next(r for r in config.model_list() if r["id"] == "openai/gpt-6-sol")
        self.assertEqual(row["contextWindow"], 1050000)
        self.assertTrue(row["reasoning"])


class AddingAModelByIdAlone(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from backend.main import app
        from backend.ai import engine

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig = config.MODELS_FILE
        self.addCleanup(self._restore)
        config.MODELS_FILE = Path(self._tmp.name) / "models.json"
        config.MODELS_FILE.write_text(json.dumps({
            "default": "", "providers": {"openai": {
                "baseUrl": "https://api.openai.com/v1", "apiKey": "",
                "models": []}},
        }), encoding="utf-8")
        self._engine = engine
        self._orig_details = engine.remote_model_details
        self.addCleanup(self._restore_details)
        self.client = TestClient(app)

    def _restore(self):
        config.MODELS_FILE = self._orig

    def _restore_details(self):
        self._engine.remote_model_details = self._orig_details

    def test_the_add_model_endpoint_fills_the_published_config(self):
        r = self.client.post("/api/providers/openai/models", json={"id": "gpt-6-sol"})
        self.assertEqual(r.status_code, 200, r.text[:300])
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["model"]["contextWindow"], 1050000)
        self.assertTrue(body["model"]["reasoning"])
        self.assertEqual(body["model"]["thinkingSource"], model_catalog.CATALOG_SOURCE)

    def test_a_typed_number_still_wins(self):
        r = self.client.post("/api/providers/openai/models",
                             json={"id": "gpt-6-sol", "contextWindow": 54321})
        self.assertEqual(r.json()["model"]["contextWindow"], 54321)

    def test_a_provider_can_be_added_by_name_alone(self):
        self._engine.remote_model_details = lambda *a, **k: []
        r = self.client.post("/api/providers", json={"name": "deepseek"})
        body = r.json()
        self.assertTrue(body["ok"], body)
        reg = json.loads(config.MODELS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(reg["providers"]["deepseek"]["baseUrl"],
                         "https://api.deepseek.com")
        self.assertEqual(reg["providers"]["deepseek"]["apiKey"], "DEEPSEEK_API_KEY")

    def test_the_catalog_endpoints_answer(self):
        r = self.client.get("/api/catalog/providers")
        ids = [p["id"] for p in r.json()["providers"]]
        self.assertIn("openai", ids)
        r = self.client.get("/api/catalog/models", params={"provider": "openai",
                                                           "q": "gpt-6"})
        ids = [m["id"] for m in r.json()["models"]]
        self.assertIn("gpt-6-sol", ids)


class AProviderTypedInAnyCase(unittest.TestCase):
    """The measured bug: a 1M model compacted every prompt or two.

    Model ids are matched case-insensitively; provider ids were matched exactly. A
    provider typed as `Alibaba` never met the catalog's `alibaba`, so every model
    under it kept contextWindow 0 - and a zero window is not a generous default, it
    is the 120,000-character fallback, about 30k tokens. The mid-turn fold fires on
    that budget, so a 1M-token model was summarised every prompt or two. The same
    miss withheld the reasoning flag and the thinking ladder.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig = config.MODELS_FILE
        self.addCleanup(self._restore)
        config.MODELS_FILE = Path(self._tmp.name) / "models.json"
        config.MODELS_FILE.write_text(json.dumps({
            "default": "Alibaba/qwen3.7-max",
            "providers": {"Alibaba": {
                "baseUrl": "https://example.invalid/v1", "apiKey": "",
                "models": [{"id": "qwen3.7-max", "name": "qwen3.7-max",
                            "reasoning": False, "contextWindow": 0,
                            "maxTokens": 0}]}},
        }), encoding="utf-8")

    def _restore(self):
        config.MODELS_FILE = self._orig

    def test_the_catalog_finds_a_mixed_case_provider(self):
        self.assertTrue(model_catalog.find("Alibaba", "qwen3.7-max"))
        self.assertTrue(model_catalog.find("ALIBABA", "qwen3.7-max"))
        self.assertTrue(model_catalog.provider("Alibaba"))
        self.assertTrue(model_catalog.models_for("Alibaba"))

    def test_resolve_model_fills_the_window_and_the_reasoning_flag(self):
        m = config.resolve_model("Alibaba/qwen3.7-max")
        self.assertEqual(m["contextWindow"], 1000000)
        self.assertTrue(m["reasoning"])

    def test_the_budget_is_proportionate_and_not_the_small_fallback(self):
        from backend import agent
        budget = agent.context_budget("Alibaba/qwen3.7-max")
        self.assertGreater(budget, config.AGENT_CONTEXT_BUDGET * 5,
                           "a 1M window must not be budgeted as 30k tokens")

    def test_a_modest_transcript_is_not_folded_on_a_large_window(self):
        from backend import agent
        # ~300k characters: over the old 240k fallback threshold, far under what a
        # 1M window allows. This is the symptom, stated as a test.
        rows = []
        for n in range(40):
            rows.append({"role": "user" if n % 2 == 0 else "assistant",
                         "content": "x" * 7500})
        rec = {"model": "Alibaba/qwen3.7-max", "messages": rows}
        self.assertFalse(agent.should_compact(rec),
                         "a 1M model folded a 75k-token transcript")

    def test_an_unknown_provider_still_borrows_nothing(self):
        # The guard the case fix must not weaken: a typo is not a known provider.
        self.assertIsNone(model_catalog.find("NotAVendor", "qwen3.7-max"))
        self.assertIsNone(model_catalog.provider("NotAVendor"))


if __name__ == "__main__":
    unittest.main()