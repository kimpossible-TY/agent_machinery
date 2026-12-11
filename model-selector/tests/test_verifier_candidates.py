import json
from pathlib import Path
import unittest

from model_selector.core import verifier_candidates
from model_selector.readiness import resolve_catalog


class VerifierCandidatesTests(unittest.TestCase):
    def test_role_tools_tiers_and_opengateway_price_order(self):
        source = Path(__file__).resolve().parents[1] / "config/catalog.local.json"
        catalog = json.loads(source.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        ids = {"opencode-deepseek-ultrafast", "opencode-ergo-ultrafast"}
        profiles = [p for p in catalog["profiles"] if p["id"] in ids]
        catalog["routing_preferences"]["code-tester"] = [p["id"] for p in profiles]
        for expensive, cheap in (profiles, list(reversed(profiles))):
            pricing = {"models": {
                p["model"].removeprefix("opengateway/"): {
                    "prompt_per_1m": cost, "completion_per_1m": cost, "cache_read_per_1m": cost,
                } for p, cost in [(expensive, 2), (cheap, 1)]
            }}
            resolved = resolve_catalog(catalog, None, pricing=pricing)
            def select(tools):
                return [p["id"] for p in verifier_candidates(resolved, "code-tester", tools, [2])["candidates"]]
            self.assertEqual(select(["repository", "shell"]), [cheap["id"], expensive["id"]])
            self.assertEqual(select(["unavailable-tool"]), [])
