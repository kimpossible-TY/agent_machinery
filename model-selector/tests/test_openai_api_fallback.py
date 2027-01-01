import copy
import json
from pathlib import Path
import unittest

from model_selector.core import route, verifier_candidates
from model_selector.inventory import check_catalog

ROOT = Path(__file__).resolve().parents[1]


def _tier3_decision():
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {
                "type": "score",
                "score": 2.9,
                "probabilities": {"0": 0.0, "1": 0.0, "2": 0.1, "3": 0.9},
                "confidence": 0.95,
            },
            "impact": {
                "type": "score",
                "score": 1.0,
                "probabilities": {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.0},
                "confidence": 1.0,
            },
        }
    }


class OpenCodeOpenAiApiFallbackTests(unittest.TestCase):
    def setUp(self):
        self.catalog = json.loads((ROOT / "config/catalog.local.json").read_text(encoding="utf-8"))
        self.base_task = json.loads((ROOT / "examples/task.json").read_text(encoding="utf-8"))

    def _activate(self, ids):
        cat = copy.deepcopy(self.catalog)
        for profile in cat["profiles"]:
            if profile["id"] in ids:
                profile["availability"] = "available"
        return cat

    def test_opencode_openai_profiles_are_fallback_only_and_static_unknown(self):
        by_id = {p["id"]: p for p in self.catalog["profiles"]}
        self.assertNotIn("opencode-openai-astra", by_id)
        p = by_id["opencode-openai-sol"]
        self.assertEqual(p["executor"], "opencode")
        self.assertEqual(p["model"], "openai/gpt-6.2-sol")
        self.assertEqual(p["quota_group"], "openai-api")
        self.assertTrue(p.get("fallback_only"))
        self.assertEqual(p["availability"], "unknown")

        inv = {
            "executors": {
                "opencode": {
                    "models": [
                        {"model": "openai/gpt-6.2-sol"},
                        {"model": "openai/gpt-6.3-astra"},
                    ]
                }
            }
        }
        checks = {c["profile_id"]: c for c in check_catalog(self.catalog, inv)}
        self.assertEqual(checks["opencode-openai-sol"]["registry_status"], "observed")
        self.assertNotIn("opencode-openai-astra", checks)

    def test_subscription_codex_runs_first_and_falls_back_to_opencode_openai_api(self):
        cat = self._activate({"codex-sol-62", "codex-sol-62-deep", "opencode-openai-sol"})

        normal = route({**self.base_task, "routing_intent": "review"}, cat, _tier3_decision())
        self.assertEqual(normal["status"], "assigned")
        self.assertEqual(normal["selection"]["id"], "codex-sol-62")
        self.assertEqual(normal["selection"]["quota_group"], "chatgpt-primary")
        fb_ids = [f["id"] for f in normal["fallbacks"]]
        self.assertEqual(fb_ids[-1:], ["opencode-openai-sol"])

        blocked = route(
            {**self.base_task, "routing_intent": "review", "blocked_quota_groups": ["chatgpt-primary"]},
            cat,
            _tier3_decision(),
        )
        self.assertEqual(blocked["status"], "assigned")
        self.assertEqual(blocked["selection"]["id"], "opencode-openai-sol")
        self.assertEqual(blocked["selection"]["executor"], "opencode")
        self.assertEqual(blocked["selection"]["quota_group"], "openai-api")

        deep_blocked = route(
            {**self.base_task, "routing_intent": "deep_reasoning", "blocked_quota_groups": ["chatgpt-primary"]},
            cat,
            _tier3_decision(),
        )
        self.assertEqual(deep_blocked["status"], "assigned")
        self.assertEqual(deep_blocked["selection"]["id"], "opencode-openai-sol")

        v_normal = verifier_candidates(cat, "code-reviewer", ["repository", "shell"], [3])
        self.assertEqual(
            [c["id"] for c in v_normal["candidates"]],
            ["codex-sol-62-deep", "codex-sol-62", "opencode-openai-sol"],
        )
        v_blocked = verifier_candidates(
            cat, "code-reviewer", ["repository", "shell"], [3], blocked_groups=["chatgpt-primary"],
        )
        self.assertEqual([c["id"] for c in v_blocked["candidates"]], ["opencode-openai-sol"])


if __name__ == "__main__":
    unittest.main()
