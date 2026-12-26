"""Regression tests: stored-assignment hold, cooling resume, deferred dispatch."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from math_runner.config import MathRunnerConfig
from math_runner.selector import resolve_routing_candidates
from math_runner.state_machine import _refresh_deferred_candidates


def _profile(pid, executor, model, group, tier=3, **extra):
    p = {"id": pid, "executor": executor, "model": model, "effort": "high",
         "quota_group": group, "capability_tier": tier, "usage_rank": 3,
         "latency_rank": 3, "priority": 1, "environment": "local",
         "tools": ["repository", "shell"], "availability": "available"}
    p.update(extra)
    return p


def _catalog():
    return {"version": "t-gate2", "profiles": [
        _profile("reg-one", "codex", "gpt-reg", "chatgpt-primary"),
        _profile("free-one", "opencode", "opencode/free", "opencode-free", tier=1),
        _profile("paid-one", "opencode", "openai-sol", "opencode-paid", tier=3, fallback_only=True),
    ]}


def _cand(pid, model, group):
    return {"id": pid, "executor": "opencode", "model": model, "effort": "high",
            "environment": "local", "quota_group": group}


class MathGateReworkTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.cat = self.root / "catalog.json"
        self.cat.write_text(json.dumps(_catalog()))
        self.cfg = MathRunnerConfig.from_env(state_dir=self.root / "state",
                                             db_path=self.root / "mr.sqlite3")

    def _resolve(self, fake, **over):
        kw = dict(run_dir=self.run_dir, target_file="1.typ",
                  scope={"mode": "subsection", "subsection_ids": ["S01"]},
                  has_authoring_prompt=False, catalog_path=str(self.cat),
                  live_selector=True, now=1000)
        kw.update(over)
        rc = 0 if fake.get("status") == "assigned" else 2
        with mock.patch("math_runner.selector.recommend_model", return_value=(rc, fake, "")):
            return resolve_routing_candidates(self.cfg, **kw)

    def test_stored_assignment_hold_does_not_auto_promote_paid(self):
        fake = {"status": "needs_review",
                "reason_codes": ["stored_assignment_no_longer_available"]}
        routing = self._resolve(fake)
        self.assertEqual(routing["status"], "paused_approval")
        self.assertNotEqual(routing.get("routing_mode"), "selector_fallback")

    def test_stored_assignment_cooling_returns_paused_quota_with_resume(self):
        fake = {"status": "unavailable", "reason_codes": ["stored_assignment_cooling"],
                "quota_resets": [1200]}
        routing = self._resolve(fake)
        self.assertEqual(routing["status"], "paused_quota")
        self.assertEqual(routing["resume_after"], 1200)

    def test_assigned_preserves_deferred_and_candidate_order(self):
        fake = {"status": "assigned",
                "selection": _cand("free-one", "opencode/free", "opencode-free"),
                "fallbacks": [_cand("paid-one", "openai-sol", "opencode-paid")],
                "deferred_fallbacks": [{"id": "reg-one", "executor": "codex", "model": "gpt-reg",
                                        "effort": "high", "environment": "local",
                                        "quota_group": "chatgpt-primary"}],
                "candidate_order": ["reg-one", "free-one", "paid-one"],
                "quota_resets": [1200]}
        routing = self._resolve(fake, blocked_quota_groups=["chatgpt-primary"])
        self.assertEqual(routing["status"], "assigned")
        self.assertEqual([c["id"] for c in routing["deferred_fallbacks"]], ["reg-one"])
        self.assertEqual(routing["candidate_order"], ["reg-one", "free-one", "paid-one"])
        self.assertIn(1200, routing["quota_resets"])


class DeferredRefreshTests(unittest.TestCase):
    def test_recovered_deferred_promoted_in_candidate_order(self):
        ctx = {
            "candidates": [_cand("paid-one", "openai-sol", "opencode-paid")],
            "deferred_fallbacks": [_cand("reg-one", "gpt-reg", "chatgpt-primary")],
            "deferred_fallback_resets": {"reg-one": 1200},
            "candidate_order": ["reg-one", "paid-one"],
            "active_candidate_idx": 0,
            "quota_resets": [1200],
        }
        _refresh_deferred_candidates(ctx, now=1100)
        self.assertEqual([c["id"] for c in ctx["candidates"]], ["paid-one"])
        _refresh_deferred_candidates(ctx, now=1200)
        self.assertEqual([c["id"] for c in ctx["candidates"]], ["reg-one", "paid-one"])


if __name__ == "__main__":
    unittest.main()
