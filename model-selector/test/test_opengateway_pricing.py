import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from model_selector.core import route
from model_selector.opengateway import (
    apply_opengateway_pricing,
    effective_agent_cost,
    is_cache_fresh,
    load_or_refresh_pricing,
    parse_models_api_payload,
)
from model_selector.readiness import resolve_catalog, write_json_atomic

ROOT = Path(__file__).resolve().parents[1]


def _decision_tier2():
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {"type": "score", "score": 1.9, "probabilities": {"0": 0, "1": 0.1, "2": 0.9, "3": 0}, "confidence": 0.9},
            "impact": {"type": "score", "score": 1, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 1},
        }
    }


def _api_payload(ergo_in, ergo_out, ergo_cr, ergo_until, ds_in="0.00000015", ds_out="0.0000006", ds_cr="0.000000003"):
    return {
        "object": "list",
        "data": [
            {
                "id": "amazon/ergo-1.0-ultrafast",
                "status": "active",
                "pricing": {
                    "prompt": ergo_in,
                    "completion": ergo_out,
                    "input_cache_read": ergo_cr,
                    "discount_percent": "99",
                    "until": ergo_until,
                },
            },
            {
                "id": "deepseek/deepseek-v4.1-flash-ultrafast",
                "status": "active",
                "pricing": {
                    "prompt": ds_in,
                    "completion": ds_out,
                    "input_cache_read": ds_cr,
                    "discount_percent": "50",
                    "until": "2026-12-12T00:00:00Z",
                },
            },
        ],
    }


class OpenGatewayPricingTests(unittest.TestCase):
    def test_effective_agent_cost_lives_in_pricing_without_cycle(self):
        from model_selector.opengateway.pricing import effective_agent_cost as pricing_cost
        from model_selector.opengateway.switcher import effective_agent_cost as switcher_cost

        self.assertIs(pricing_cost, switcher_cost)
        self.assertEqual(pricing_cost({"prompt_per_1m": 1, "completion_per_1m": 2,
                                       "cache_read_per_1m": 3}), 1 + 0.8 + 360.0)


    def setUp(self):
        # Synthetic mixed-provider fixture: exercise price switching even when
        # production only has one OpenGateway route.
        source = json.loads((ROOT / "config/catalog.local.json").read_text())
        profiles = {p["id"]: p for p in source["profiles"]}
        template = profiles["opencode-deepseek-eco"]
        mixed = [
            profiles["opencode-ember"],
            dict(template, id="opencode-deepseek-ultrafast", model="opengateway/deepseek/deepseek-v4.1-flash-ultrafast"),
            dict(template, id="opencode-ergo-ultrafast", model="opengateway/amazon/ergo-1.0-ultrafast"),
            profiles["codex-sol-62"],
        ]
        self.local_catalog = {
            "version": "synthetic-price-fixture", "profiles": mixed,
            "routing_preferences": {"implementation": [p["id"] for p in mixed]},
        }
        self.base_task = json.loads((ROOT / "examples/task.json").read_text())

    def _activated(self, ids=None):
        cat = copy.deepcopy(self.local_catalog)
        for p in cat["profiles"]:
            if ids is None or p["id"] in ids:
                p["availability"] = "available"
        return cat

    def test_ergo_promo_beats_deepseek_and_reverts_when_discount_drops(self):
        # 1. Ergo 99% off ($0.01 / $0.03 / $0.0003) beats DeepSeek 50% off ($0.15 / $0.60 / $0.003).
        promo_snap = parse_models_api_payload(
            _api_payload("0.00000001", "0.00000003", "0.0000000003", "2026-12-11T00:00:00Z"),
            fetched_at=1000,
        )
        self.assertLess(
            effective_agent_cost(promo_snap["models"]["amazon/ergo-1.0-ultrafast"]),
            effective_agent_cost(promo_snap["models"]["deepseek/deepseek-v4.1-flash-ultrafast"]),
        )

        cat = self._activated()
        reordered = resolve_catalog(cat, None, pricing=promo_snap)
        impl = reordered["routing_preferences"]["implementation"]
        self.assertEqual(impl[:4], ["opencode-ember", "opencode-ergo-ultrafast", "opencode-deepseek-ultrafast", "codex-sol-62"])
        self.assertIn("+ogprice:", reordered["version"])

        task = {**self.base_task, "routing_intent": "implementation"}
        res_promo = route(task, reordered, _decision_tier2())
        self.assertEqual(res_promo["selection"]["id"], "opencode-ember")
        self.assertEqual(res_promo["fallbacks"][0]["id"], "opencode-ergo-ultrafast")

        # 2. If Ergo drops to 50% off ($0.50 / $1.50 / $0.015), DeepSeek leads the OpenGateway candidates.
        post_promo_snap = parse_models_api_payload(
            _api_payload("0.0000005", "0.0000015", "0.000000015", "2026-12-15T00:00:00Z"),
            fetched_at=2000,
        )
        reverted = resolve_catalog(cat, None, pricing=post_promo_snap)
        self.assertEqual(
            reverted["routing_preferences"]["implementation"][:4],
            ["opencode-ember", "opencode-deepseek-ultrafast", "opencode-ergo-ultrafast", "codex-sol-62"],
        )
        res_post = route(task, reverted, _decision_tier2())
        self.assertEqual(res_post["selection"]["id"], "opencode-ember")

    def test_unavailable_ergo_falls_back_to_deepseek_even_when_cheaper(self):
        promo_snap = parse_models_api_payload(
            _api_payload("0.00000001", "0.00000003", "0.0000000003", "2026-12-11T00:00:00Z"),
            fetched_at=1000,
        )
        # Only deepseek-ultrafast is verified available (e.g. API key not yet scoped for Ergo).
        cat = self._activated({"opencode-deepseek-ultrafast", "codex-sol-62"})
        reordered = resolve_catalog(cat, None, pricing=promo_snap)
        res = route({**self.base_task, "routing_intent": "implementation"}, reordered, _decision_tier2())
        self.assertEqual(res["selection"]["id"], "opencode-deepseek-ultrafast")

    def test_tier_isolation_prevents_cheaper_tier1_eco_from_jumping_tier2(self):
        cat = self._activated()
        cat["profiles"].append({
            "id": "opencode-deepseek-eco",
            "executor": "opencode",
            "model": "opengateway/deepseek/deepseek-v4.1-flash-eco",
            "effort": "default",
            "quota_group": "opengateway",
            "capability_tier": 1,
            "usage_rank": 0,
            "latency_rank": 4,
            "priority": 20,
            "environment": "local",
            "tools": ["repository", "shell"],
            "availability": "available",
        })
        cat["routing_preferences"]["implementation"].append("opencode-deepseek-eco")
        snap = {
            "schema_version": 1,
            "fetched_at": 1000,
            "ttl_sec": 900,
            "models": {
                "deepseek/deepseek-v4.1-flash-eco": {"prompt_per_1m": 0.001, "completion_per_1m": 0.001, "cache_read_per_1m": 0.0001},
                "deepseek/deepseek-v4.1-flash-ultrafast": {"prompt_per_1m": 0.15, "completion_per_1m": 0.60, "cache_read_per_1m": 0.003},
                "amazon/ergo-1.0-ultrafast": {"prompt_per_1m": 0.01, "completion_per_1m": 0.03, "cache_read_per_1m": 0.0003},
            },
        }
        reordered = apply_opengateway_pricing(cat, snap)
        impl = reordered["routing_preferences"]["implementation"]
        # Tier 1 eco stays at the end; only Tier 2 OpenGateway models swap in slots 1..2.
        self.assertEqual(impl[1], "opencode-ergo-ultrafast")
        self.assertEqual(impl[2], "opencode-deepseek-ultrafast")
        self.assertEqual(impl[-1], "opencode-deepseek-eco")

    def test_incomplete_price_requires_refresh_before_expiry(self):
        snapshot = {"schema_version": 1, "fetched_at": 1000, "ttl_sec": 900,
                    "models": {"a": {"prompt_per_1m": 1}}}
        with patch("model_selector.opengateway.pricing.load_pricing_cache", return_value=snapshot), \
                patch("model_selector.opengateway.pricing.fetch_opengateway_pricing") as fetch:
            load_or_refresh_pricing(Path("prices"), now=1001)
            fetch.assert_called_once()

    def test_symlink_cache_path_is_rejected_before_any_fetch(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "pricing.json"
            target.write_text("{}", encoding="utf-8")
            link = Path(directory) / "link.json"
            link.symlink_to(target)
            with patch("model_selector.opengateway.pricing.fetch_opengateway_pricing") as fetch:
                with self.assertRaises(ValueError):
                    load_or_refresh_pricing(link, force_refresh=True)
            fetch.assert_not_called()

    def test_cache_invalidates_on_until_expiry_and_fails_safe_offline(self):
        snap = {
            "schema_version": 1,
            "fetched_at": 1000,
            "ttl_sec": 900,
            "models": {
                "amazon/ergo-1.0-ultrafast": {
                    "prompt_per_1m": 0.01,
                    "completion_per_1m": 0.03,
                    "cache_read_per_1m": 0.0003,
                    "until_epoch": 1200,
                },
            },
        }
        tracked = {"amazon/ergo-1.0-ultrafast"}
        self.assertTrue(is_cache_fresh(snap, now=1199, tracked_model_ids=tracked))
        # Promo `until_epoch` expired at 1200 even though fetched_at + ttl_sec == 1900!
        self.assertFalse(is_cache_fresh(snap, now=1200, tracked_model_ids=tracked))

        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "opengateway_pricing.local.json"
            write_json_atomic(cache_path, snap)
            with patch(
                "model_selector.opengateway.pricing.fetch_opengateway_pricing",
                side_effect=urllib.error.URLError("offline"),
            ):
                fallback = load_or_refresh_pricing(cache_path, catalog=self.local_catalog, now=1500, write_atomic=write_json_atomic)
            self.assertEqual(fallback, snap)

            missing_path = Path(td) / "nonexistent.json"
            with patch(
                "model_selector.opengateway.pricing.fetch_opengateway_pricing",
                side_effect=urllib.error.URLError("offline"),
            ):
                self.assertIsNone(load_or_refresh_pricing(missing_path, catalog=self.local_catalog, now=1500))


if __name__ == "__main__":
    unittest.main()
