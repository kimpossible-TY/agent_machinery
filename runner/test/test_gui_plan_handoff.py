"""Regression tests for GUI plan handoff (background -> live) and plan confinement."""
from contextlib import closing
import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from omb_runner import gui_backends, repo_profile, state_machine, store, verifiers
from omb_runner.adapters import CliResult
from omb_runner.config import RunnerConfig
from omb_runner.verifiers import gui as gui_mod
from omb_runner.verifiers.gui import (
    _effective_plan_source,
    _has_pending_matching_gui_live,
    _prepare_bound_acceptance_plan,
    _resolve_gui_plan_source,
    reuse_background_cases,
    skip_live_after_background,
)
from omb_runner.verifiers.gui_plan import (
    MAX_PLAN_BYTES,
    background_plan_matches_live,
    plan_source_digest,
    read_plan_bytes,
    required_case_ids_from_plan,
)


def _plan(path, cases):
    path.write_text(json.dumps({
        "schema_version": 1, "stage": "bound", "revision": "a" * 40,
        "artifact_id": "sha256:" + "0" * 64, "cases": cases,
    }), encoding="utf-8")
    return path


class GuiPlanConfinementTests(unittest.TestCase):
    def test_relative_symlink_escape_rejected_before_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            outside = _plan(root / "outside.json", [])
            (repo / "link.json").symlink_to(outside)
            with self.assertRaises(ValueError):
                _resolve_gui_plan_source(repo, {"acceptance_plan_path": "link.json"}, {}, {})
            with self.assertRaises(ValueError):
                _resolve_gui_plan_source(repo, {"acceptance_plan_path": "../outside.json"}, {}, {})

    def test_relative_inside_and_explicit_absolute_external_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            inside = _plan(repo / "plan.json", [])
            (repo / "alias.json").symlink_to(inside)
            self.assertEqual(
                _resolve_gui_plan_source(repo, {"acceptance_plan_path": "alias.json"}, {}, {}), inside)
            external = _plan(root / "external.json", [])
            self.assertEqual(
                _resolve_gui_plan_source(repo, {"acceptance_plan_path": str(external)}, {}, {}), external)
            self.assertIsNone(_resolve_gui_plan_source(repo, {}, {}, {}))

    def test_prepare_does_not_follow_symlink_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            real = _plan(root / "real.json", [])
            link = root / "link.json"
            link.symlink_to(real)
            cfg = SimpleNamespace()
            _, _, _, err = _prepare_bound_acceptance_plan(
                cfg, plan_src=link,
                run={"current_sha": "a" * 40, "repo_root": str(root)},
                default_owner="o", artifact_id="sha256:" + "0" * 64, reports_dir=root)
            self.assertEqual(err, f"acceptance_plan_unreadable:{link}")


class GuiPlanHandoffTests(unittest.TestCase):
    def _ctx(self, root, plan, digest=None, deferred=(), passed=None):
        return {
            "gui_background_completed": True,
            "gui_background_plan_source": str(plan),
            "gui_background_plan_digest": digest if digest is not None else plan_source_digest(plan),
            "gui_bound_acceptance_plan_path": str(plan),
            "gui_deferred_cases": list(deferred),
            "gui_passed_cases": passed or {},
            "acceptance_plan_path": str(plan),
        }

    def test_changed_content_same_path_blocks_skip_and_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan = _plan(root / "plan.json", [{"id": "c1", "required": True}, {"id": "c2", "required": True}])
            ctx = self._ctx(root, plan, digest=hashlib.sha256(b"old").hexdigest(),
                            passed={"c1": {}, "c2": {}})
            spec = {"strategy": "gui-live", "role": "gui-live"}
            self.assertFalse(skip_live_after_background(ctx, spec, plan_src=plan, repo_root=root))
            self.assertFalse(reuse_background_cases(ctx, spec, plan_src=plan, repo_root=root))

    def test_different_live_plan_blocks_skip_and_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan = _plan(root / "plan.json", [{"id": "c1", "required": True}])
            other = _plan(root / "other.json", [{"id": "c1", "required": True}])
            ctx = self._ctx(root, plan, passed={"c1": {}})
            ctx.pop("acceptance_plan_path")
            spec = {"strategy": "gui-live", "role": "gui-live", "acceptance_plan_path": str(other)}
            self.assertFalse(skip_live_after_background(ctx, spec, repo_root=root))
            self.assertFalse(reuse_background_cases(ctx, spec, repo_root=root))

    def test_valid_unchanged_plan_skips_only_when_required_covered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan = _plan(root / "plan.json", [{"id": "c1", "required": True}, {"id": "c2", "required": True}])
            spec = {"strategy": "gui-live", "role": "gui-live"}
            ctx = self._ctx(root, plan, passed={"c1": {}, "c2": {}})
            self.assertTrue(skip_live_after_background(ctx, spec, plan_src=plan, repo_root=root))
            incomplete = self._ctx(root, plan, passed={"c1": {}})
            self.assertFalse(skip_live_after_background(incomplete, spec, plan_src=plan, repo_root=root))
            deferred = self._ctx(root, plan, deferred=["c2"], passed={"c1": {}})
            self.assertFalse(skip_live_after_background(deferred, spec, plan_src=plan, repo_root=root))
            self.assertTrue(reuse_background_cases(deferred, spec, plan_src=plan, repo_root=root))

    def test_no_plan_legacy_skip_preserved(self):
        ctx = {"gui_background_completed": True, "gui_deferred_cases": [], "gui_passed_cases": {"c1": {}}}
        spec = {"strategy": "gui-live", "role": "gui-live"}
        self.assertTrue(skip_live_after_background(ctx, spec))
        self.assertTrue(reuse_background_cases(ctx, spec))

    def test_live_unspecified_inherits_background_plan_in_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan = _plan(root / "plan.json", [{"id": "c1", "required": True}, {"id": "c2", "required": True}])
            ctx = self._ctx(root, plan, deferred=["c2"], passed={"c1": {"status": "passed"}})
            ctx.pop("acceptance_plan_path")  # background-only plan
            ctx["task_snapshot"] = {}
            run = {"run_id": "r1", "task_id": "t", "current_sha": "a" * 40, "repo_root": str(root)}
            cfg = SimpleNamespace(state_dir=root / "state")
            with patch.object(repo_profile, "load_run_profile", return_value={}):
                result = gui_mod._run_gui_verify(
                    None, cfg, run, ctx, {"role": "gui-live", "strategy": "gui-live"},
                    pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
            self.assertEqual(result, ([], "paused_approval", "awaiting_live_gui_authorization"))
            handoff = json.loads(
                (root / "state" / "runs" / "r1" / "reports" / "gui-live-handoff.json").read_text(encoding="utf-8"))
            self.assertEqual(handoff["acceptance_plan_path"], str(plan))
            self.assertEqual(handoff["deferred_cases"], ["c2"])
            self.assertEqual(handoff["passed_background_cases"], ["c1"])

    def test_deferred_without_any_plan_is_blocked_not_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ctx = {"task_snapshot": {}, "gui_background_completed": True,
                   "gui_deferred_cases": ["c2"], "gui_passed_cases": {"c1": {}},
                   "live_gui_authorized": True}
            run = {"run_id": "r1", "task_id": "t", "current_sha": "a" * 40, "repo_root": str(root)}
            cfg = SimpleNamespace(state_dir=root / "state")
            with patch.object(repo_profile, "load_run_profile", return_value={}):
                _, outcome, _ = gui_mod._run_gui_verify(
                    None, cfg, run, ctx, {"role": "gui-live", "strategy": "gui-live"},
                    pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
            self.assertEqual(outcome, "done")
            result = ctx["verification_results"]["gui-live"]
            self.assertEqual(result["verdict"], "blocked")
            self.assertTrue(any("gui_deferred_cases_without_acceptance_plan:c2" in f for f in result["findings"]))

    def test_changed_plan_live_is_not_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan = _plan(root / "plan.json", [{"id": "c1", "required": True}])
            ctx = self._ctx(root, plan, digest=hashlib.sha256(b"old").hexdigest(), passed={"c1": {}})
            ctx["task_snapshot"] = {}
            run = {"run_id": "r1", "task_id": "t", "current_sha": "a" * 40, "repo_root": str(root)}
            cfg = SimpleNamespace(state_dir=root / "state")
            with patch.object(repo_profile, "load_run_profile", return_value={}):
                result = gui_mod._run_gui_verify(
                    None, cfg, run, ctx, {"role": "gui-live", "strategy": "gui-live"},
                    pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
            self.assertEqual(result, ([], "paused_approval", "awaiting_live_gui_authorization"))
            self.assertNotIn("gui-live", ctx.get("verification_results") or {})


class GuiPlanHandoffBlockerTests(unittest.TestCase):
    def _base(self, root):
        plan = _plan(root / "plan.json", [{"id": "c1", "required": True}])
        return plan

    def test_explicit_live_plan_without_background_stamp_fails_closed(self):
        # Blocker 1: explicit live plan + only gui_bound_acceptance_plan_path
        # (pre-PR46 persisted run) must not reuse/skip.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan = self._base(root)
            ctx = {
                "gui_background_completed": True,
                "gui_bound_acceptance_plan_path": str(plan),
                "gui_passed_cases": {"c1": {}},
                "gui_deferred_cases": [],
                "acceptance_plan_path": str(plan),
            }
            spec = {"strategy": "gui-live", "role": "gui-live"}
            self.assertFalse(background_plan_matches_live(ctx, spec, repo_root=root))
            self.assertFalse(skip_live_after_background(ctx, spec, repo_root=root))
            self.assertFalse(reuse_background_cases(ctx, spec, repo_root=root))

    def test_empty_or_missing_digest_fails_closed_when_plan_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan = self._base(root)
            spec = {"strategy": "gui-live", "role": "gui-live"}
            for digest in ("", False, 0, None):
                ctx = {
                    "gui_background_completed": True,
                    "gui_background_plan_source": str(plan),
                    "gui_background_plan_digest": digest,
                    "gui_passed_cases": {"c1": {}},
                    "gui_deferred_cases": [],
                }
                with self.subTest(digest=repr(digest)):
                    self.assertFalse(background_plan_matches_live(
                        ctx, spec, plan_src=plan, repo_root=root))
                    self.assertFalse(skip_live_after_background(
                        ctx, spec, plan_src=plan, repo_root=root))
            # Bound plan set but no bg/live source: not the legacy no-plan path.
            ctx = {"gui_bound_acceptance_plan_path": str(plan),
                   "gui_background_plan_digest": None}
            self.assertFalse(background_plan_matches_live(ctx, spec))

    def test_skip_uses_resolved_live_plan_from_gui_cfg(self):
        # Blocker 2: with gui_cfg naming planB, skip must be False even
        # though the live spec omits its own plan.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = self._base(root)
            plan_b = _plan(root / "plan-b.json", [{"id": "c1", "required": True}])
            ctx = {
                "gui_background_completed": True,
                "gui_background_plan_source": str(plan_a),
                "gui_background_plan_digest": plan_source_digest(plan_a),
                "gui_bound_acceptance_plan_path": str(plan_a),
                "gui_passed_cases": {"c1": {}},
                "gui_deferred_cases": [],
            }
            spec = {"strategy": "gui-live", "role": "gui-live"}
            self.assertFalse(skip_live_after_background(
                ctx, spec, repo_root=root, gui_cfg={"acceptance_plan_path": str(plan_b)}))
            self.assertTrue(skip_live_after_background(
                ctx, spec, repo_root=root,
                gui_cfg={"acceptance_plan_path": str(plan_a)}))

    def test_effective_source_prefers_background_source_when_source_changed(self):
        # Blocker 3: stale cached bound is not reused after source change.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan = self._base(root)
            old_digest = plan_source_digest(plan)
            bound = _plan(root / "bound.json", [{"id": "c1", "required": True}])
            run = {"current_sha": "a" * 40}
            spec = {"strategy": "gui-live", "role": "gui-live"}
            ctx = {
                "gui_background_plan_source": str(plan),
                "gui_background_plan_digest": old_digest,
                "gui_bound_acceptance_plan_path": str(bound),
                "gui_bound_plan_sha": "a" * 40,
            }
            kw = dict(mode="live", resolved_plan_src=None, repo_root=root, gui_cfg={})
            self.assertEqual(_effective_plan_source(ctx, spec, run, **kw), bound)
            # Source plan changes (new required case) -> digest mismatch.
            _plan(plan, [{"id": "c1", "required": True}, {"id": "c2", "required": True}])
            self.assertEqual(_effective_plan_source(ctx, spec, run, **kw), plan)
            # Background mode never inherits.
            self.assertIsNone(_effective_plan_source(
                ctx, spec, run, mode="background", resolved_plan_src=None,
                repo_root=root, gui_cfg={}))

    def test_pending_gui_live_matches_only_same_or_unspecified_plan(self):
        # Blocker 4 (background side): deferral-with-pass requires a
        # pending live verifier on the same/inherited plan.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = self._base(root)
            plan_b = _plan(root / "plan-b.json", [{"id": "c1", "required": True}])
            ctx = {
                "gui_background_plan_source": str(plan_a),
                "gui_background_plan_digest": plan_source_digest(plan_a),
                "verification_results": {},
                "verification_specs": [
                    {"role": "gui-live", "strategy": "gui-live",
                     "acceptance_plan_path": str(plan_b)}],
            }
            self.assertFalse(_has_pending_matching_gui_live(ctx, root, {}))
            ctx["verification_specs"] = [
                {"role": "gui-live", "strategy": "gui-live"}]
            self.assertTrue(_has_pending_matching_gui_live(ctx, root, {}))
            ctx["verification_specs"] = [
                {"role": "gui-live", "strategy": "gui-live",
                 "acceptance_plan_path": str(plan_a)}]
            self.assertTrue(_has_pending_matching_gui_live(ctx, root, {}))

    def test_deferred_cases_with_different_live_plan_are_blocked(self):
        # Blocker 4 (live side, pr38 spirit): deferred cases from planA
        # must not be dropped when live runs planB.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = self._base(root)
            plan_b = _plan(root / "plan-b.json", [{"id": "c9", "required": True}])
            ctx = {
                "task_snapshot": {},
                "gui_background_completed": True,
                "gui_background_plan_source": str(plan_a),
                "gui_background_plan_digest": plan_source_digest(plan_a),
                "gui_passed_cases": {"c1": {}},
                "gui_deferred_cases": ["c1"],
                "live_gui_authorized": True,
            }
            run = {"run_id": "r1", "task_id": "t", "current_sha": "a" * 40,
                   "repo_root": str(root)}
            cfg = SimpleNamespace(state_dir=root / "state")
            spec = {"role": "gui-live", "strategy": "gui-live",
                    "acceptance_plan_path": str(plan_b)}
            with patch.object(repo_profile, "load_run_profile", return_value={}):
                _, outcome, _ = gui_mod._run_gui_verify(
                    None, cfg, run, ctx, spec,
                    pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
            self.assertEqual(outcome, "done")
            result = ctx["verification_results"]["gui-live"]
            self.assertEqual(result["verdict"], "blocked")
            self.assertTrue(any("gui_deferred_cases_plan_mismatch:c1" in f
                                for f in result["findings"]))

    def test_fix_loop_resets_background_plan_stamp(self):
        # Blocker 5: FIX_LOOP clears the PR46 stamp keys.
        from omb_runner import state_machine
        run = {
            "run_id": "r1", "retry_count": 0,
            "context": {
                "gui_background_plan_source": "stale.json",
                "gui_background_plan_digest": "stale-digest",
                "fix_feedback": {},
            },
        }
        captured = {}

        def fake_commit(conn, run_id, **kwargs):
            captured.update(kwargs)
            return kwargs

        with patch.object(state_machine.store, "commit_step", side_effect=fake_commit):
            state_machine._handle_fix_loop(None, SimpleNamespace(), run, lambda: 100)
        self.assertIsNone(captured["context"]["gui_background_plan_source"])
        self.assertIsNone(captured["context"]["gui_background_plan_digest"])
        self.assertEqual(captured["context"]["gui_bound_acceptance_plans"], {})


def _design_plan(path, case_ids):
    cases = [{
        "id": cid,
        "task_ref": "t1",
        "feature_id": "f1",
        "role": "tester",
        "mode": "native_interaction",
        "required": True,
        "preconditions": ["app ready"],
        "steps": ["click button"],
        "expected": ["state changes"],
    } for cid in case_ids]
    path.write_text(json.dumps({
        "schema_version": 1,
        "project_id": "gui-proj",
        "plan_id": "gui-plan",
        "task_id": "t1",
        "stage": "design",
        "target_surface": "native",
        "features": [{"id": "f1", "required_modes": ["native_interaction"]}],
        "cases": cases,
    }), encoding="utf-8")
    return path


def _passed_row(plan, contracts, cid, shot):
    case = next(c for c in plan["cases"] if c["id"] == cid)
    return {
        "id": cid,
        "owner": case["owner"],
        "mode": case["mode"],
        "revision": plan["revision"],
        "artifact_id": plan["artifact_id"],
        "status": "passed",
        "assignment_ref": "assign-1",
        "result_ref": "result-1",
        "observed_at": "2026-12-29T00:00:00+09:00",
        "observed": "verified in mock backend",
        "evidence": [str(shot)],
        "contract_sha256": contracts[cid],
    }


def _blocked_row(plan, cid):
    case = next(c for c in plan["cases"] if c["id"] == cid)
    return {
        "id": cid,
        "owner": case["owner"],
        "mode": case["mode"],
        "revision": plan["revision"],
        "artifact_id": plan["artifact_id"],
        "status": "blocked",
        "blocker": {
            "reason": "requires headed live screen",
            "owner": "gui-live",
            "next_action": "run live verification",
        },
    }


class _FakeGuiBackend:
    name = "mock-gui"

    def __init__(self, audit_path):
        self.audit_path = audit_path

    def prepare_session(self, *args, **kwargs):
        return SimpleNamespace(env_overrides=(), audit_log_path=self.audit_path)

    def build_tool_instructions(self, session, artifacts_dir=None):
        return ""

    def audit_trace(self, session):
        return SimpleNamespace(
            policy_violations=[], total_calls=1, observation_calls=1,
            action_calls=0, raw_events=[])


class _FakeGuiRunner:
    def __init__(self):
        self.calls = []
        self.scripts = []

    def enqueue(self, script):
        self.scripts.append(script)

    def __call__(self, req, config):
        role = req.step_name.split(":", 1)[1]
        m_plan = re.search(r"Bound plan JSON path: `([^`]+)`", req.prompt)
        m_out = re.search(r"Write your acceptance results JSON to: `([^`]+)`", req.prompt)
        self_sentinel = self
        if not m_plan or not m_out:
            raise AssertionError("mock GUI verifier prompt lacks bound plan or results path")
        bound_path = Path(m_plan.group(1))
        results_path = Path(m_out.group(1))
        bound_plan = json.loads(bound_path.read_text(encoding="utf-8"))
        contracts = dict(re.findall(
            r"- `([^`]+)` .*?contract_sha256='([0-9a-f]{64})'", req.prompt))
        artifacts_dir = results_path.parent / "gui-artifacts" / role
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        shot = artifacts_dir / f"shot-{len(self_sentinel.calls)}.png"
        shot.write_bytes(b"\x89PNG\r\n\x1a\nmock")
        if not self_sentinel.scripts:
            raise AssertionError("unexpected mock GUI verifier call")
        script = self_sentinel.scripts.pop(0)
        cases, verdict = script(role, bound_plan, contracts, shot)
        results_path.write_text(json.dumps({
            "schema_version": bound_plan.get("schema_version", 1),
            "project_id": bound_plan.get("project_id"),
            "plan_id": bound_plan.get("plan_id"),
            "task_id": bound_plan.get("task_id"),
            "revision": bound_plan.get("revision"),
            "artifact_id": bound_plan.get("artifact_id"),
            "cases": cases,
        }) + "\n", encoding="utf-8")
        self_sentinel.calls.append({
            "role": role,
            "bound_path": bound_path,
            "bound_plan": bound_plan,
            "contracts": dict(contracts),
            "results": list(cases),
        })
        return CliResult(
            "ok", 0, "mock-conv",
            {
                "role": role,
                "verdict": verdict,
                "findings": [],
                "checked_sha": bound_plan.get("revision"),
                "evidence": [str(shot)],
                "unverified_items": [],
                "next_action": None,
            },
            "", "", None, None,
        )


def _exercise_gui_verify(root, ctx, spec, runner, *, run_id):
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / "app.bin").exists():
        (repo / "app.bin").write_bytes(b"mock-app-binary")
    sha = "a" * 40
    cfg = RunnerConfig(
        state_dir=root / "state",
        db_path=root / "runner.sqlite3",
    )
    run = {"run_id": run_id, "task_id": "t1", "current_sha": sha,
           "repo_root": str(repo), "base_sha": sha}
    backend = _FakeGuiBackend(str(root / "audit.jsonl"))
    with closing(store.connect(root / "runner.sqlite3")) as conn:
        store.create_run(
            conn,
            run_id=run_id,
            plan_id="p",
            task_id="t1",
            repo_root=str(repo),
            base_sha=sha,
            context={"task_snapshot": {}},
            authorized=True,
            max_retries=0,
            now=1000,
        )
        with (
            patch.object(repo_profile, "load_run_profile", return_value={}),
            patch.object(
                gui_backends, "resolve_gui_backend",
                return_value=(backend, SimpleNamespace(
                    ready=True, reason="", next_step=None, details={}), None)),
            patch.object(gui_backends, "probe_frontmost_app", return_value={}),
            patch.object(gui_backends, "trace_supports_receipt", return_value=False),
            patch.object(gui_mod._pkg(), "_capture_diff_bundle",
                         return_value={"changed_files": []}),
            patch.object(gui_mod._pkg(), "_snapshot_worktree_files", return_value={}),
            patch.object(gui_mod._pkg(), "run_cli", side_effect=runner),
        ):
            return gui_mod._run_gui_verify(
                conn, cfg, run, ctx, spec,
                pick_candidate_fn=lambda _ctx, _spec: {
                    "id": "mock", "executor": "opencode", "model": "mock",
                    "effort": None, "quota_group": "mock-group"},
                next_attempt_fn=lambda _conn, _rid, _step: 1,
                now_fn=lambda: 1000,
            )


class GuiBoundPlanCacheRegressionTests(unittest.TestCase):
    def test_matching_explicit_plan_preserves_background_bound_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            artifact = repo / "app.bin"
            artifact.write_bytes(b"background-bound-artifact")
            plan = _design_plan(root / "design.json", ["c1", "c2"])
            expected_artifact = gui_backends.compute_artifact_id(artifact)
            ctx = {
                "task_snapshot": {},
                "verification_results": {},
                "verification_specs": [{"role": "gui-live", "strategy": "gui-live"}],
                "acceptance_plan_path": str(plan),
                "live_gui_authorized": True,
            }
            runner = _FakeGuiRunner()
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "c1", shot),
                 _blocked_row(plan_data, "c2")], "blocked"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-background", "strategy": "gui-background",
                 "artifact_path": "app.bin", "required": True},
                runner, run_id="r-match-bg",
            )
            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["verification_results"]["gui-background"]["verdict"], "pass")
            self.assertEqual(ctx["gui_deferred_cases"], ["c2"])
            self.assertEqual(runner.calls[0]["bound_plan"]["artifact_id"], expected_artifact)
            bg_bound_path = ctx["gui_bound_acceptance_plan_path"]

            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "c2", shot)], "pass"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-live", "strategy": "gui-live", "required": True},
                runner, run_id="r-match-live",
            )
            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["verification_results"]["gui-live"]["verdict"], "pass")
            self.assertEqual(runner.calls[1]["bound_plan"]["artifact_id"], expected_artifact)
            self.assertEqual(str(runner.calls[1]["bound_path"]), bg_bound_path)
            merged = json.loads(
                (root / "state" / "runs" / "r-match-live" / "reports"
                 / "acceptance-results.json").read_text(encoding="utf-8"))
            self.assertEqual([c["id"] for c in merged["cases"]], ["c1", "c2"])
            self.assertTrue(all(c["status"] == "passed" for c in merged["cases"]))

    def test_bound_cache_is_isolated_per_plan_and_verified_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = _design_plan(root / "plan-a.json", ["c1"])
            plan_b = _design_plan(root / "plan-b.json", ["c2"])
            ctx = {
                "task_snapshot": {},
                "verification_results": {},
                "verification_specs": [{"role": "gui-live", "strategy": "gui-live"}],
                "acceptance_plan_path": str(plan_a),
                "live_gui_authorized": True,
            }
            runner = _FakeGuiRunner()
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "c1", shot)], "pass"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-background", "strategy": "gui-background", "required": True},
                runner, run_id="r-cache-a",
            )
            self.assertEqual(outcome, "done")
            bound_a = Path(ctx["gui_bound_acceptance_plan_path"])
            self.assertEqual(
                [c["id"] for c in json.loads(bound_a.read_text(encoding="utf-8"))["cases"]],
                ["c1"])

            ctx["acceptance_plan_path"] = str(plan_b)
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "c2", shot)], "pass"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-live", "strategy": "gui-live", "required": True},
                runner, run_id="r-cache-b",
            )
            self.assertEqual(outcome, "done")
            bound_b = Path(ctx["gui_bound_acceptance_plan_path"])
            self.assertNotEqual(bound_a, bound_b)
            self.assertTrue(bound_a.is_file())
            self.assertEqual(
                [c["id"] for c in json.loads(bound_a.read_text(encoding="utf-8"))["cases"]],
                ["c1"])
            self.assertEqual(
                [c["id"] for c in json.loads(bound_b.read_text(encoding="utf-8"))["cases"]],
                ["c2"])
            self.assertGreaterEqual(len(ctx.get("gui_bound_acceptance_plans") or {}), 2)

            ctx.pop("acceptance_plan_path")
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "c1", shot)], "pass"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-live", "strategy": "gui-live",
                 "only_unresolved": False, "required": True},
                runner, run_id="r-cache-omitted",
            )
            self.assertEqual(outcome, "done")
            self.assertEqual(
                [c["id"] for c in runner.calls[-1]["bound_plan"]["cases"]], ["c1"])
            self.assertEqual(ctx["verification_results"]["gui-live"]["verdict"], "pass")


class GuiLiveLeaseRegressionTests(unittest.TestCase):
    def test_changed_plan_after_skip_selection_acquires_foreground_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            sha = "a" * 40
            plan = _design_plan(root / "plan.json", ["c1"])
            ctx = {
                "task_snapshot": {"task_id": "t1", "write_paths": [], "resources": []},
                "verification_preflight": {"fingerprint": "fp", "dirty": True},
                "verification_specs": [{
                    "role": "gui-live", "strategy": "gui-live",
                    "read_only": False, "resources": ["os:foreground-focus"],
                    "profile": None, "required": True,
                }],
                "verification_results": {},
                "candidates": [{
                    "id": "mock", "executor": "opencode", "model": "mock",
                    "effort": None, "environment": "local", "quota_group": "mock-group",
                }],
                "verifier_profile_id": "mock",
                "live_gui_authorized": True,
                "gui_background_completed": True,
                "gui_deferred_cases": [],
                "gui_passed_cases": {"c1": {"status": "passed"}},
                "gui_background_plan_source": str(plan),
                "gui_background_plan_digest": plan_source_digest(plan),
                "acceptance_plan_path": str(plan),
            }
            config = RunnerConfig(state_dir=root / "state", db_path=root / "runner.sqlite3")
            with closing(store.connect(root / "runner.sqlite3")) as conn:
                run = store.create_run(
                    conn,
                    run_id="r-changed-plan",
                    plan_id="p",
                    task_id="t1",
                    repo_root=str(repo),
                    base_sha=sha,
                    context=ctx,
                    authorized=True,
                    max_retries=0,
                    now=1000,
                )
                observed = {}

                class _StopAtPrepare:
                    name = "mock-gui"

                    def prepare_session(self, *args, **kwargs):
                        observed["lease_rows"] = conn.execute(
                            "SELECT resource_key, run_id FROM resource_leases "
                            "WHERE run_id=? AND resource_key=? AND expires_at>?",
                            ("r-changed-plan", "res:os:foreground-focus", 1000),
                        ).fetchall()
                        raise RuntimeError("stop_at_prepare")

                backend = _StopAtPrepare()
                original = verifiers.run_specialized_verifier

                def mutate_plan_then_run(conn_arg, config_arg, run_arg, ctx_arg, spec_arg, **kwargs):
                    _design_plan(plan, ["c1", "c2"])
                    return original(conn_arg, config_arg, run_arg, ctx_arg, spec_arg, **kwargs)

                with (
                    patch.object(state_machine, "_policy_snapshot", return_value="fp"),
                    patch.object(repo_profile, "load_run_profile", return_value={}),
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(
                        backend, SimpleNamespace(
                            ready=True, reason="", next_step=None, details={}), None)),
                    patch.object(state_machine.verifiers, "run_specialized_verifier",
                                 side_effect=mutate_plan_then_run),
                    patch.object(state_machine.store, "acquire_leases",
                                 wraps=store.acquire_leases) as acquire,
                ):
                    with self.assertRaisesRegex(RuntimeError, "stop_at_prepare"):
                        state_machine._handle_verifying(conn, config, run, lambda: 1000)
                self.assertEqual(acquire.call_count, 1)
                self.assertEqual(
                    [tuple(row) for row in observed.get("lease_rows", [])],
                    [("res:os:foreground-focus", "r-changed-plan")])
                self.assertEqual(
                    conn.execute(
                        "SELECT count(*) FROM resource_leases WHERE run_id=?",
                        ("r-changed-plan",)).fetchone()[0],
                    0)


class GuiPlanReadBoundaryTests(unittest.TestCase):
    def test_read_rejects_static_plan_over_16_mib_before_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oversized.json"
            with path.open("wb") as handle:
                handle.truncate(MAX_PLAN_BYTES + 1)
            self.assertEqual(MAX_PLAN_BYTES, 16 * 1024 * 1024)
            self.assertIsNone(read_plan_bytes(path))
            self.assertIsNone(plan_source_digest(path))
            self.assertIsNone(required_case_ids_from_plan(path))

    def test_read_bounds_cumulative_bytes_when_file_grows_while_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "growing.json"
            with path.open("wb") as handle:
                handle.truncate(MAX_PLAN_BYTES)
            real_read = os.read
            produced = 0

            def growing_read(fd, count):
                nonlocal produced
                chunk = real_read(fd, count)
                produced += len(chunk)
                if chunk:
                    with path.open("ab") as handle:
                        handle.write(b"x")
                return chunk

            with patch("omb_runner.verifiers.gui_plan.os.read", side_effect=growing_read):
                self.assertIsNone(read_plan_bytes(path))
            self.assertLessEqual(produced, MAX_PLAN_BYTES + 65536)


if __name__ == "__main__":
    unittest.main()
