import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from model_selector.cli import recommend
from model_selector.core import InvalidInput, route
from model_selector.readiness import resolve_catalog

ROOT = Path(__file__).resolve().parents[1]


def decision_for_tier(tier):
    """Build an offline Decision fixture requiring the given capability tier (1..3)."""
    score = {1: 0.9, 2: 1.9, 3: 2.8}[tier]
    probs = {
        1: {"0": 0.1, "1": 0.9, "2": 0, "3": 0},
        2: {"0": 0, "1": 0.1, "2": 0.9, "3": 0},
        3: {"0": 0, "1": 0, "2": 0.2, "3": 0.8},
    }[tier]
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {"type": "score", "score": score, "probabilities": probs, "confidence": 0.9},
            "impact": {"type": "score", "score": 1, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 1},
        }
    }


class GeminiPolicyTests(unittest.TestCase):
    def setUp(self):
        self.local_catalog = json.loads((ROOT / "config/catalog.local.json").read_text())
        self.base_task = json.loads((ROOT / "examples/task.json").read_text())

    def activated_catalog(self, ids=None):
        profiles = {p["id"]: dict(availability="available", verified_by="operator", verified_at=100)
                    for p in self.local_catalog["profiles"] if ids is None or p["id"] in ids}
        readiness = dict(schema_version=1, profiles=profiles, quota_groups={}, updated_at=100)
        return resolve_catalog(self.local_catalog, readiness, now=100)

    def test_local_catalog_structure_inactivity_and_removed_models(self):
        profiles = self.local_catalog["profiles"]
        self.assertEqual(self.local_catalog["version"], "local-candidates-2026-12-15-v9")
        self.assertTrue(all(p["availability"] == "unknown" for p in profiles))
        by_id = {p["id"]: p for p in profiles}
        self.assertEqual({p["family"] for p in profiles},
                         {"ember", "deepseek", "sol", "neon"})
        self.assertEqual(by_id["opencode-ember"]["model"], "meta/muse-ember-1.1")
        eco = by_id["opencode-deepseek-eco"]
        self.assertEqual(eco["model"], "opengateway/deepseek/deepseek-v4.1-flash-eco")
        self.assertEqual((eco["capability_tier"], eco["quota_group"]), (2, "opengateway"))
        for pid in ("codex-sol-62", "codex-sol-62-deep"):
            self.assertEqual(by_id[pid]["model"], "gpt-6.2-sol")
        for order in self.local_catalog["routing_preferences"].values():
            self.assertTrue(set(order) <= by_id.keys())
            self.assertEqual(len(order), len(set(order)))
        gemini_profiles = [p for p in profiles if p["family"] == "neon"]
        self.assertEqual(len(gemini_profiles), 4)
        for p in gemini_profiles:
            self.assertEqual(p["quota_group"], "google-primary")
            self.assertNotIn("fallback_only", p)
            if p["executor"] == "opencode":
                self.assertEqual(p["effort"], "model-defined")

        self.assertEqual(
            {k: by_id["agy-neon-high"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "agy-neon-high", "executor": "agy", "model": "gemini-4-neon-high", "effort": "high", "capability_tier": 3, "usage_rank": 3, "latency_rank": 3, "priority": 15, "quota_group": "google-primary"},
        )
        self.assertEqual(
            {k: by_id["opencode-neon-high"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "opencode-neon-high", "executor": "opencode", "model": "google/antigravity-gemini-4-neon-high", "effort": "model-defined", "capability_tier": 3, "usage_rank": 3, "latency_rank": 3, "priority": 16, "quota_group": "google-primary"},
        )
        self.assertEqual(
            {k: by_id["agy-neon-xhigh"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "agy-neon-xhigh", "executor": "agy", "model": "gemini-4-neon-xhigh", "effort": "xhigh", "capability_tier": 3, "usage_rank": 4, "latency_rank": 4, "priority": 17, "quota_group": "google-primary"},
        )
        self.assertEqual(
            {k: by_id["opencode-neon-xhigh"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "opencode-neon-xhigh", "executor": "opencode", "model": "google/antigravity-gemini-4-neon-xhigh", "effort": "model-defined", "capability_tier": 3, "usage_rank": 4, "latency_rank": 4, "priority": 18, "quota_group": "google-primary"},
        )

        result = route(self.base_task, self.local_catalog, decision_for_tier(1))
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason_codes"], ["no_available_eligible_profile"])

    def test_legacy_local_catalog_structure_inactivity_and_removed_models(self):
        self.local_catalog = json.loads((ROOT / "tests/fixtures/catalog.local-v7.json").read_text())
        profiles = self.local_catalog["profiles"]
        self.assertEqual(self.local_catalog["version"], "local-candidates-2026-12-12-v7")
        self.assertEqual(len(profiles), 19)
        self.assertTrue(all(p["availability"] == "unknown" for p in profiles))
        self.assertEqual([p["id"] for p in profiles if p.get("fallback_only", False)], ["opencode-ergo"])

        by_id = {p["id"]: p for p in profiles}
        removed_ids = {
            "agy-flash",
            "opencode-flash",
            "agy-argon",
            "opencode-gemini",
            "agy-hydrogen-xhigh",
            "opencode-hydrogen-xhigh",
        }
        self.assertTrue(removed_ids.isdisjoint(by_id))
        self.assertFalse(any("carbon" in p["model"].lower() or "carbon" in p["id"].lower() for p in profiles))

        non_gemini_ids = {
            "codex-luna",
            "codex-terra",
            "codex-sol",
            "codex-sol-deep",
            "opencode-ember",
            "opencode-deepseek-ultrafast",
            "opencode-ergo-ultrafast",
            "opencode-ergo",
            "opencode-deepseek",
        }
        self.assertTrue(non_gemini_ids.issubset(by_id))
        self.assertEqual(
            {k: by_id["opencode-deepseek-ultrafast"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "opencode-deepseek-ultrafast", "executor": "opencode", "model": "opengateway/deepseek/deepseek-v4.1-flash-ultrafast", "effort": "default", "capability_tier": 2, "usage_rank": 2, "latency_rank": 1, "priority": 5, "quota_group": "opengateway"},
        )
        self.assertEqual(
            {k: by_id["opencode-ergo-ultrafast"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "opencode-ergo-ultrafast", "executor": "opencode", "model": "opengateway/amazon/ergo-1.0-ultrafast", "effort": "default", "capability_tier": 2, "usage_rank": 2, "latency_rank": 1, "priority": 6, "quota_group": "opengateway"},
        )
        self.assertEqual(
            {k: by_id["opencode-ergo"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group", "fallback_only")},
            {"id": "opencode-ergo", "executor": "opencode", "model": "amazon-bedrock/global.amazon.ergo-1.0", "effort": "default", "capability_tier": 3, "usage_rank": 2, "latency_rank": 1, "priority": 19, "quota_group": "aws-bedrock", "fallback_only": True},
        )
        gemini_profiles = [p for p in profiles if p["id"] not in non_gemini_ids]
        self.assertEqual(len(gemini_profiles), 10)
        for p in gemini_profiles:
            self.assertEqual(p["quota_group"], "google-primary")
            self.assertNotIn("fallback_only", p)
            if p["executor"] == "opencode":
                self.assertEqual(p["effort"], "model-defined")

        self.assertEqual(
            {k: by_id["agy-neon-high"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "agy-neon-high", "executor": "agy", "model": "gemini-4-neon-high", "effort": "high", "capability_tier": 3, "usage_rank": 3, "latency_rank": 3, "priority": 15, "quota_group": "google-primary"},
        )
        self.assertEqual(
            {k: by_id["opencode-neon-high"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "opencode-neon-high", "executor": "opencode", "model": "google/antigravity-gemini-4-neon-high", "effort": "model-defined", "capability_tier": 3, "usage_rank": 3, "latency_rank": 3, "priority": 16, "quota_group": "google-primary"},
        )
        self.assertEqual(
            {k: by_id["agy-neon-xhigh"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "agy-neon-xhigh", "executor": "agy", "model": "gemini-4-neon-xhigh", "effort": "xhigh", "capability_tier": 3, "usage_rank": 4, "latency_rank": 4, "priority": 17, "quota_group": "google-primary"},
        )
        self.assertEqual(
            {k: by_id["opencode-neon-xhigh"][k] for k in ("id", "executor", "model", "effort", "capability_tier", "usage_rank", "latency_rank", "priority", "quota_group")},
            {"id": "opencode-neon-xhigh", "executor": "opencode", "model": "google/antigravity-gemini-4-neon-xhigh", "effort": "model-defined", "capability_tier": 3, "usage_rank": 4, "latency_rank": 4, "priority": 18, "quota_group": "google-primary"},
        )

        result = route(self.base_task, self.local_catalog, decision_for_tier(1))
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason_codes"], ["no_available_eligible_profile"])

    def test_routing_preferences_hydrogen_and_neon_stages(self):
        self.local_catalog = json.loads((ROOT / "tests/fixtures/catalog.local-v7.json").read_text())
        catalog = self.activated_catalog()
        cases = [
            ("routine", 1, ["codex-luna", "agy-hydrogen-low", "opencode-deepseek"]),
            ("implementation", 2, ["opencode-ember", "opencode-deepseek-ultrafast", "opencode-ergo-ultrafast", "codex-terra", "agy-hydrogen-high", "opencode-hydrogen-high"]),
            ("implementation", 3, ["codex-sol", "agy-neon-high", "opencode-neon-high"]),
            ("review", 3, ["codex-sol", "agy-neon-high", "opencode-neon-high"]),
            ("math", 2, ["codex-sol", "agy-neon-high"]),
            ("analysis", 2, ["agy-neon-high", "opencode-neon-high", "codex-terra"]),
            ("documentation", 1, ["opencode-deepseek", "agy-hydrogen-low", "codex-luna"]),
            ("deep_reasoning", 3, ["agy-neon-xhigh", "opencode-neon-xhigh"]),
        ]
        for intent, tier, expected in cases:
            with self.subTest(intent=intent, tier=tier):
                task = dict(self.base_task, routing_intent=intent)
                result = route(task, catalog, decision_for_tier(tier))
                ids = [p["id"] for p in [result["selection"], *result["fallbacks"]]]
                self.assertEqual(ids[:len(expected)], expected)
                remaining = self.activated_catalog(set(ids) - {expected[0]})
                self.assertEqual(route(task, remaining, decision_for_tier(tier))["selection"]["id"], expected[1])

    def test_routing_preferences_by_domain_and_tier(self):
        catalog = self.activated_catalog()
        cases = [
            ("routine", 1, ["opencode-ember", "opencode-deepseek-eco"]),
            ("implementation", 2, ["opencode-deepseek-eco", "opencode-ember", "codex-sol-62"]),
            ("implementation", 3, ["codex-sol-62", "agy-neon-high", "opencode-neon-high"]),
            ("debugging", 2, ["opencode-deepseek-eco", "codex-sol-62"]),
            ("refactoring", 2, ["opencode-deepseek-eco", "agy-neon-high"]),
            ("review", 3, ["codex-sol-62", "agy-neon-high", "opencode-neon-high"]),
            ("math", 2, ["codex-sol-62", "agy-neon-high"]),
            ("analysis", 2, ["agy-neon-high", "opencode-neon-high"]),
            ("documentation", 1, ["opencode-ember", "opencode-deepseek-eco"]),
            ("deep_reasoning", 3, ["codex-sol-62-deep", "codex-sol-62"]),
        ]
        for intent, tier, expected in cases:
            with self.subTest(intent=intent, tier=tier):
                task = dict(self.base_task, routing_intent=intent)
                result = route(task, catalog, decision_for_tier(tier))
                ids = [p["id"] for p in [result["selection"], *result["fallbacks"]]]
                self.assertEqual(ids[:len(expected)], expected)
                remaining = self.activated_catalog(set(ids) - {expected[0]})
                self.assertEqual(route(task, remaining, decision_for_tier(tier))["selection"]["id"], expected[1])

    def test_bilingual_goal_hints_are_secondary_to_explicit_intent_and_hard_filters(self):
        catalog = self.activated_catalog()
        for goal, expected, intent in (
            ("수치해석 PDE 구현", "codex-sol-62", "math"),
            ("이 알고리즘의 수렴성을 증명해줘", "codex-sol-62", "math"),
            ("Analyze the repository", "agy-neon-high", "analysis"),
            ("저장소 구조 분석", "agy-neon-high", "analysis"),
            ("오탈자 수정", "opencode-ember", "routine"),
            ("Fix a parser bug", "opencode-deepseek-eco", "implementation"),
        ):
            with self.subTest(goal=goal):
                result = route(dict(self.base_task, goal=goal), catalog, decision_for_tier(1))
                self.assertEqual(result["selection"]["id"], expected)
                self.assertEqual(result["assessment"]["routing_intent"], intent)
        task = dict(self.base_task, goal="PDE solver", routing_intent="documentation")
        self.assertEqual(route(task, catalog, decision_for_tier(1))["selection"]["id"], "opencode-ember")
        self.assertNotEqual(route(task, catalog, decision_for_tier(3))["selection"]["id"], "opencode-ember")
        self.assertEqual(route(dict(task, required_tools=["gui"]), catalog, decision_for_tier(1))["status"],
                         "unavailable")

    def test_pinned_worker_preserves_inferred_domain_for_verification(self):
        task = dict(self.base_task, goal="수학 계산", requested_profile="opencode-deepseek-eco")
        result = route(task, self.activated_catalog())
        self.assertEqual(result["selection"]["id"], "opencode-deepseek-eco")
        self.assertEqual(result["assessment"], {"spec_status": "not_evaluated", "routing_intent": "math", "minimum_tier": 2})

    def test_synthetic_fallback_only_ordering_and_requested_profile_priority(self):
        synthetic_catalog = {
            "version": "synthetic-fallback-test-v1",
            "routing_preferences": {
                "routine": ["primary-a", "primary-b", "synth-fb-a", "synth-fb-b"],
            },
            "profiles": [
                {
                    "id": "synth-fb-a",
                    "executor": "agy",
                    "model": "synthetic-fallback-a",
                    "effort": "low",
                    "quota_group": "synth-primary",
                    "capability_tier": 1,
                    "usage_rank": 0,
                    "latency_rank": 0,
                    "priority": 1,
                    "fallback_only": True,
                    "environment": "local",
                    "tools": ["repository", "shell"],
                    "availability": "available",
                },
                {
                    "id": "primary-a",
                    "executor": "agy",
                    "model": "synthetic-primary-a",
                    "effort": "low",
                    "quota_group": "synth-primary",
                    "capability_tier": 1,
                    "usage_rank": 2,
                    "latency_rank": 2,
                    "priority": 10,
                    "environment": "local",
                    "tools": ["repository", "shell"],
                    "availability": "available",
                },
                {
                    "id": "primary-b",
                    "executor": "opencode",
                    "model": "synthetic-primary-b",
                    "effort": "model-defined",
                    "quota_group": "synth-primary",
                    "capability_tier": 2,
                    "usage_rank": 3,
                    "latency_rank": 3,
                    "priority": 11,
                    "environment": "local",
                    "tools": ["repository", "shell"],
                    "availability": "available",
                },
                {
                    "id": "synth-fb-b",
                    "executor": "opencode",
                    "model": "synthetic-fallback-b",
                    "effort": "model-defined",
                    "quota_group": "synth-primary",
                    "capability_tier": 1,
                    "usage_rank": 0,
                    "latency_rank": 0,
                    "priority": 2,
                    "fallback_only": True,
                    "environment": "local",
                    "tools": ["repository", "shell"],
                    "availability": "available",
                },
            ],
        }

        for pref in ("balanced", "quality", "economy"):
            res = route({**self.base_task, "preference": pref}, synthetic_catalog, decision_for_tier(1))
            ids = [res["selection"]["id"]] + [f["id"] for f in res["fallbacks"]]
            self.assertEqual(ids[-2:], ["synth-fb-a", "synth-fb-b"])

        routine = route({**self.base_task, "routing_intent": "routine"}, synthetic_catalog, decision_for_tier(1))
        routine_ids = [routine["selection"]["id"]] + [f["id"] for f in routine["fallbacks"]]
        self.assertEqual(routine_ids, ["primary-a", "primary-b", "synth-fb-a", "synth-fb-b"])

        # Only fallback_only profiles available -> selected automatically
        fb_only = copy.deepcopy(synthetic_catalog)
        for p in fb_only["profiles"]:
            if not p.get("fallback_only"):
                p["availability"] = "unavailable"
        res_fb = route({**self.base_task, "routing_intent": "routine"}, fb_only, decision_for_tier(1))
        self.assertEqual(res_fb["selection"]["id"], "synth-fb-a")
        self.assertEqual([f["id"] for f in res_fb["fallbacks"]], ["synth-fb-b"])

        # Explicit requested_profile overrides fallback_only and bypasses classification,
        # while preserving eligible non-fallback_only profiles at >= chosen capability_tier
        # so runner retry escalation and 429/timeout fallback remain functional.
        explicit = route({**self.base_task, "requested_profile": "synth-fb-b"}, synthetic_catalog)
        self.assertEqual(explicit["status"], "assigned")
        self.assertEqual(explicit["selection"]["id"], "synth-fb-b")
        self.assertEqual(explicit["reason_codes"], ["user_selected_profile"])
        self.assertEqual([f["id"] for f in explicit["fallbacks"]], ["primary-a", "primary-b"])

        # Real local catalog: requested_profile=opencode-deepseek-eco keeps eligible
        # >= capability_tier peers + tier-3 escalation fallbacks, and excludes lower-tier
        # profiles and all fallback-only API profiles.
        local_active = self.activated_catalog()
        explicit_og = route(
            {**self.base_task, "routing_intent": "implementation", "requested_profile": "opencode-deepseek-eco"},
            local_active,
        )
        self.assertEqual(explicit_og["status"], "assigned")
        self.assertEqual(explicit_og["selection"]["id"], "opencode-deepseek-eco")
        self.assertEqual(explicit_og["reason_codes"], ["user_selected_profile"])
        og_fb_ids = [f["id"] for f in explicit_og["fallbacks"]]
        self.assertIn("codex-sol-62", og_fb_ids)
        self.assertIn("agy-neon-high", og_fb_ids)
        self.assertNotIn("opencode-openai-sol", og_fb_ids)

    def test_google_quota_block_excludes_all_gemini_across_executors(self):
        gemini_ids = {p["id"] for p in self.local_catalog["profiles"] if p["quota_group"] == "google-primary"}
        self.assertEqual(len(gemini_ids), 4)
        catalog = self.activated_catalog()

        # Independent fallback remains when non-google profiles are available
        task = {**self.base_task, "routing_intent": "routine", "blocked_quota_groups": ["google-primary"]}
        res = route(task, catalog, decision_for_tier(1))
        self.assertEqual(res["status"], "assigned")
        returned_ids = {res["selection"]["id"], *(f["id"] for f in res["fallbacks"])}
        self.assertTrue(returned_ids.isdisjoint(gemini_ids))

        # No independent eligible profile -> unavailable
        google_only = self.activated_catalog(gemini_ids)
        unavail = route(task, google_only, decision_for_tier(1))
        self.assertEqual(unavail["status"], "unavailable")
        self.assertEqual(unavail["reason_codes"], ["no_available_eligible_profile"])

    def test_backward_compat_unknown_intent_and_partial_revmux_catalog(self):
        legacy_catalog = json.loads((ROOT / "examples/catalog.json").read_text())
        self.assertEqual(route(self.base_task, legacy_catalog, decision_for_tier(2))["selection"]["id"], "standard")

        catalog = self.activated_catalog()
        unknown_intent = route({**self.base_task, "routing_intent": "unknown_intent"}, catalog, decision_for_tier(1))
        plain = route(self.base_task, {**catalog, "infer_intent": False}, decision_for_tier(1))
        self.assertEqual(unknown_intent["selection"], plain["selection"])
        self.assertEqual(unknown_intent["fallbacks"], plain["fallbacks"])

        # Partial / Revmux-filtered catalog keeps routing_preferences while only retaining a subset of profiles
        revmux_partial = {**catalog, "profiles": [p for p in catalog["profiles"] if p["executor"] == "opencode"]}
        partial_res = route({**self.base_task, "routing_intent": "implementation"}, revmux_partial, decision_for_tier(2))
        self.assertEqual(partial_res["selection"]["id"], "opencode-deepseek-eco")

        partial_deep = route({**self.base_task, "routing_intent": "deep_reasoning"}, revmux_partial, decision_for_tier(3))
        self.assertEqual(partial_deep["selection"]["id"], "opencode-neon-xhigh")

        codex_partial = {**catalog, "profiles": [p for p in catalog["profiles"] if p["executor"] == "codex"]}
        codex_res = route({**self.base_task, "routing_intent": "implementation"}, codex_partial, decision_for_tier(2))
        self.assertEqual(codex_res["selection"]["id"], "codex-sol-62")

        with self.assertRaises(InvalidInput):
            route({**self.base_task, "routing_intent": "   "}, catalog, decision_for_tier(1))

    def test_offline_cache_reuse_and_unavailable_needs_review(self):
        catalog = self.activated_catalog()
        task = {**self.base_task, "routing_intent": "implementation"}
        fixture = decision_for_tier(2)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.sqlite3"
            first = recommend(task, catalog, fixture, state)
            self.assertEqual(first["status"], "assigned")
            self.assertEqual(first["task_id"], task["task_id"])
            self.assertEqual(first["selection"]["id"], "opencode-deepseek-eco")
            self.assertTrue(first["simulation"])
            self.assertFalse(first["execution_authorized"])

            with patch("model_selector.cli.read_api_key") as read_key, \
                 patch("model_selector.cli.evaluate") as api:
                reused = recommend(task, catalog, None, state, live=True)
                read_key.assert_not_called()
                api.assert_not_called()
            self.assertTrue(reused["reused"])
            self.assertTrue(reused["simulation"])
            self.assertFalse(reused["execution_authorized"])
            self.assertEqual(reused["task_id"], task["task_id"])
            self.assertEqual(reused["selection"], first["selection"])

            # Previously selected profile becomes unavailable -> needs_review
            for p in catalog["profiles"]:
                if p["id"] == "opencode-deepseek-eco":
                    p["availability"] = "unavailable"
            with patch("model_selector.cli.read_api_key") as read_key, \
                 patch("model_selector.cli.evaluate") as api:
                review = recommend(task, catalog, None, state, live=True)
                read_key.assert_not_called()
                api.assert_not_called()
            self.assertEqual(review["status"], "needs_review")
            self.assertEqual(review["task_id"], task["task_id"])
            self.assertEqual(review["reason_codes"], ["stored_assignment_no_longer_available"])
            self.assertEqual(review["previous_selection"], first["selection"])


if __name__ == "__main__":
    unittest.main()
