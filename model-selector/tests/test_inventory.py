import unittest
from model_selector.inventory import check_catalog, parse_models


class InventoryTests(unittest.TestCase):
    def test_agy_ignores_progress_and_deduplicates(self):
        self.assertEqual(parse_models("agy", "Fetching available models...\nx-high\tX\nx-high\tX\n"), [{"model": "x-high"}])

    def test_opencode_requires_provider(self):
        self.assertEqual(parse_models("opencode", "warning text\nprovider/model\nmodel\n"), [{"model": "provider/model"}])

    def test_registry_does_not_promote_availability(self):
        p = {"id": "test", "executor": "codex", "model": "x", "effort": "ultra", "availability": "unknown"}
        i = {"executors": {"codex": {"models": [{"model": "x", "efforts": ["high"]}]}}}
        result = check_catalog({"profiles": [p]}, i)[0]
        self.assertEqual(result["registry_status"], "unsupported_effort")
        self.assertEqual(p["availability"], "unknown")

    def test_missing_registry_model(self):
        p = {"id": "test", "executor": "agy", "model": "x", "effort": "high", "availability": "unknown"}
        self.assertEqual(check_catalog({"profiles": [p]}, {"executors": {}})[0]["registry_status"], "model_not_observed")
