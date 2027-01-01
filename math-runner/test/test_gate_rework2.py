"""Regression tests: stored-assignment hold, cooling resume, deferred dispatch."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from math_runner import selector as math_selector
from math_runner import state_machine as math_state_machine
from math_runner import store as math_store
from math_runner.config import MathRunnerConfig
from math_runner.selector import resolve_routing_candidates
from math_runner.state_machine import _refresh_deferred_candidates, _refresh_dispatch_state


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


def _recommendation(fake, rc=0):
    def recommend(config, **kwargs):
        # Match the real --resolved-output protocol, including on cooldown.
        directory = Path(kwargs["task_path"]).parent
        effective = directory / "resolved-catalog.json"
        snapshot = effective if effective.is_file() else Path(kwargs["catalog_path"])
        (directory / "selector-resolved-catalog.json").write_bytes(snapshot.read_bytes())
        return rc, fake, ""
    return recommend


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
        with mock.patch("math_runner.selector.recommend_model", side_effect=_recommendation(fake, rc)):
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


class MathGateRework2Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.cat = self.root / "catalog.json"
        self.cat.write_text(json.dumps(_catalog()))
        repo = Path(__file__).resolve().parents[2]
        self.cfg = replace(
            MathRunnerConfig.from_env(state_dir=self.root / "state",
                                      db_path=self.root / "mr.sqlite3"),
            model_selector_root=repo / "model-selector",
        )

    def _write_ready(self, data):
        path = self.root / "ready.json"
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        return path

    def test_readiness_cooldown_does_not_change_selector_task_identity(self):
        ready = self._write_ready({
            "schema_version": 1, "updated_at": 1000, "profiles": {},
            "quota_groups": {"chatgpt-primary": {"blocked_until": 1500, "reason": "quota_429"}},
        })
        captured = []
        fake = {
            "status": "assigned",
            "selection": _cand("free-one", "opencode/free", "opencode-free"),
            "fallbacks": [_cand("paid-one", "openai-sol", "opencode-paid")],
            "deferred_fallbacks": [{"id": "reg-one", "executor": "codex", "model": "gpt-reg",
                                    "effort": "high", "environment": "local",
                                    "quota_group": "chatgpt-primary"}],
            "deferred_fallback_resets": {"reg-one": 1500},
            "candidate_order": ["reg-one", "free-one", "paid-one"],
            "quota_resets": [1500],
        }

        def fake_recommend(config, **kwargs):
            captured.append(json.loads(Path(kwargs["task_path"]).read_text()))
            return _recommendation(fake)(config, **kwargs)

        kwargs = dict(run_dir=self.run_dir, target_file="1.typ",
                      scope={"mode": "subsection", "subsection_ids": ["S01"]},
                      has_authoring_prompt=False, catalog_path=str(self.cat),
                      readiness_path=str(ready), live_selector=True, now=1000)
        with mock.patch("math_runner.selector.recommend_model", side_effect=fake_recommend):
            first = resolve_routing_candidates(self.cfg, **kwargs)
        self.assertEqual(first["status"], "assigned")
        self.assertNotIn("chatgpt-primary", captured[0].get("blocked_quota_groups", []))
        self.assertEqual(captured[0]["task_id"], math_selector.build_math_selector_input(
            target_file="1.typ", scope={"mode": "subsection", "subsection_ids": ["S01"]},
            has_authoring_prompt=False)["task_id"])

        ready = self._write_ready({
            "schema_version": 1, "updated_at": 1000, "profiles": {}, "quota_groups": {},
        })
        with mock.patch("math_runner.selector.recommend_model", side_effect=fake_recommend):
            second = resolve_routing_candidates(
                self.cfg, **{**kwargs, "readiness_path": str(ready)})
        self.assertEqual(second["status"], "assigned")
        self.assertEqual(captured[0]["task_id"], captured[1]["task_id"])
        self.assertEqual(captured[1]["task_id"], captured[0]["task_id"])

    def test_deferred_fallback_resets_keep_distinct_per_candidate_deadlines(self):
        catalog = _catalog()
        catalog["profiles"].append(_profile("reg-two", "codex", "gpt-two", "chatgpt-primary"))
        self.cat.write_text(json.dumps(catalog))
        fake = {
            "status": "assigned",
            "selection": _cand("free-one", "opencode/free", "opencode-free"),
            "fallbacks": [_cand("paid-one", "openai-sol", "opencode-paid")],
            "deferred_fallbacks": [
                {"id": "reg-one", "executor": "codex", "model": "gpt-reg",
                 "effort": "high", "environment": "local", "quota_group": "chatgpt-primary"},
                {"id": "reg-two", "executor": "codex", "model": "gpt-two",
                 "effort": "high", "environment": "local", "quota_group": "chatgpt-primary"},
            ],
            "deferred_fallback_resets": {"reg-one": 1500, "reg-two": 1200},
            "candidate_order": ["reg-one", "reg-two", "free-one", "paid-one"],
            "quota_resets": [1200, 1500],
        }
        with mock.patch("math_runner.selector.recommend_model", side_effect=_recommendation(fake)):
            routing = resolve_routing_candidates(
                self.cfg, run_dir=self.run_dir, target_file="1.typ",
                scope={"mode": "subsection", "subsection_ids": ["S01"]},
                has_authoring_prompt=False, catalog_path=str(self.cat),
                live_selector=True, now=1000)
        self.assertEqual(routing["status"], "assigned")
        self.assertEqual(routing["deferred_fallback_resets"],
                         {"reg-one": 1500, "reg-two": 1200})

    def test_dispatch_refresh_applies_extended_cooldown_auth_failure_and_expiry(self):
        catalog = {"version": "t-refresh", "profiles": [
            _profile("p1", "codex", "m1", "g1"),
            _profile("p2", "codex", "m2", "g2"),
        ]}
        self.cat.write_text(json.dumps(catalog))
        p1 = _cand("p1", "m1", "g1")
        p1["executor"] = "codex"
        p2 = _cand("p2", "m2", "g2")
        p2["executor"] = "codex"
        ctx = {
            "routing_request": {"catalog_path": str(self.cat), "readiness_path": ""},
            "candidates": [p1, p2],
            "approved_candidates": {"p1": p1, "p2": p2},
            "candidate_order": ["p1", "p2"],
            "deferred_fallbacks": [],
            "deferred_fallback_resets": {},
            "active_candidate_idx": 0,
            "blocked_quota_groups": [],
            "disabled_profiles": [],
            "quota_resets": [],
            "runtime_cooldowns": {},
        }
        ready = self._write_ready({
            "schema_version": 1, "updated_at": 1000,
            "profiles": {"p2": {"availability": "unavailable"}},
            "quota_groups": {"g1": {"blocked_until": 1500, "reason": "quota_429"}},
        })
        ctx["routing_request"]["readiness_path"] = str(ready)
        self.assertTrue(_refresh_dispatch_state(ctx, self.cfg, "run-refresh", 1000))
        self.assertEqual(ctx["candidates"], [])
        self.assertEqual([c["id"] for c in ctx["deferred_fallbacks"]], ["p1"])
        self.assertEqual(ctx["deferred_fallback_resets"], {"p1": 1500})
        self.assertEqual(ctx["blocked_quota_groups"], ["g1"])
        self.assertEqual(ctx["quota_resets"], [1500])

        # Cooldown expires and the auth-failed profile is explicitly re-verified.
        ready = self._write_ready({
            "schema_version": 1, "updated_at": 1000,
            "profiles": {"p2": {"availability": "available", "verified_by": "operator",
                                "verified_at": 900}},
            "quota_groups": {"g1": {"blocked_until": 900, "reason": "quota_429"}},
        })
        ctx["routing_request"]["readiness_path"] = str(ready)
        self.assertTrue(_refresh_dispatch_state(ctx, self.cfg, "run-refresh", 1000))
        self.assertEqual([c["id"] for c in ctx["candidates"]], ["p1", "p2"])
        self.assertEqual(ctx["deferred_fallbacks"], [])
        self.assertEqual(ctx["blocked_quota_groups"], [])
        self.assertEqual(ctx["quota_resets"], [])

    def test_authoring_and_aci_paths_fail_closed_when_dispatch_refresh_fails(self):
        for state_name in ("AUTHORING", "ARCHITECT_REWRITE"):
            with self.subTest(state_name=state_name):
                conn = math_store.connect(self.root / f"{state_name}.sqlite3")
                self.addCleanup(conn.close)
                run_id = f"run-{state_name}"
                ctx = {
                    "scope": {"mode": "subsection", "subsection_ids": ["S01"]},
                    "scope_args": {"subsection_id": "S01"},
                    "routing_request": {},
                    "candidates": [],
                }
                math_store.create_run(
                    conn, run_id=run_id, target_file=str(self.root / "1.typ"),
                    repo_root=str(self.root), scope_mode="subsection",
                    base_sha256="a" * 64, context=ctx, authorized=True, now=1000)
                math_store.commit_step(conn, run_id, next_state="SCOPE_VALIDATED",
                                       reason="fixture", context=ctx, now=1000)
                math_store.commit_step(conn, run_id, next_state="MODEL_SELECTED",
                                       reason="fixture", context=ctx, now=1000)
                next_state = "AUTHORING" if state_name == "AUTHORING" else "GATING"
                math_store.commit_step(conn, run_id, next_state=next_state,
                                       reason="fixture", context=ctx, now=1000)
                if state_name == "ARCHITECT_REWRITE":
                    math_store.commit_step(conn, run_id, next_state="ARCHITECT_REWRITE",
                                           reason="fixture", context=ctx, now=1000)
                run = math_store.load_run(conn, run_id)
                with mock.patch("math_runner.state_machine._refresh_dispatch_state",
                                return_value=False) as refresh:
                    if state_name == "AUTHORING":
                        outcome = math_state_machine._execute_cli_with_boundary(
                            conn, self.cfg, run, state_name="AUTHORING",
                            step_name="authoring", prompt="p",
                            allow_session_resume=True, now_fn=lambda: 1000)
                        committed = outcome[1]
                    else:
                        committed = math_state_machine._execute_aci_repair_step(
                            conn, self.cfg, run, state_name="ARCHITECT_REWRITE",
                            mode="expand_structure", step_prefix="architect_rewrite",
                            now_fn=lambda: 1000)
                self.assertEqual(refresh.call_count, 1)
                self.assertEqual(committed["state"], "BLOCKED")
                rows = conn.execute(
                    "SELECT reason FROM transition_events WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
                    (run_id,)).fetchall()
                self.assertEqual(rows[0]["reason"], "dispatch_readiness_unavailable")


if __name__ == "__main__":
    unittest.main()
