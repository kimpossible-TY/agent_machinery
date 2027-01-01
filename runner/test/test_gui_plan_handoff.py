"""Regression tests for GUI plan handoff (background -> live) and plan confinement."""
from contextlib import closing
import hashlib
import json
import os
import re
import subprocess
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


def _persist_background_passes(root, ctx, sha):
    results = root / "legacy-background.json"
    rows = [dict(row, id=cid, revision=sha) for cid, row in ctx["gui_passed_cases"].items()]
    results.write_text(json.dumps({"revision": sha, "cases": rows}), encoding="utf-8")
    ctx["gui_background_results_path"] = str(results)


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
            _persist_background_passes(root, ctx, run["current_sha"])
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
                "task_snapshot": {"acceptance": ["check the GUI"]},
                "gui_background_plan_source": "stale.json",
                "gui_background_plan_digest": "stale-digest",
                "gui_background_handoffs": {
                    "gui-background": {"plan_source": "stale.json",
                                       "deferred_cases": ["c1"],
                                       "target_roles": ["gui-live"]},
                },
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
        self.assertEqual(captured["context"]["gui_background_handoffs"], {})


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
        artifacts_dir = results_path.parent / "gui-artifacts" / gui_backends.gui_role_token(role)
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


def _candidate_git_repo(root):
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
             *args], cwd=repo, text=True).strip()
    git("init", "-q")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git("add", "src/app.py")
    git("commit", "-qm", "base")
    base_sha = git("rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    git("add", "src/app.py")
    git("commit", "-qm", "candidate")
    current_sha = git("rev-parse", "HEAD")
    return repo, base_sha, current_sha


def _real_verifying_run(root, repo, base_sha, current_sha, ctx, *, run_id, config):
    conn = store.connect(root / "runner.sqlite3")
    try:
        run = store.create_run(
            conn,
            run_id=run_id,
            plan_id="p",
            task_id="t1",
            repo_root=str(repo),
            base_sha=base_sha,
            context=ctx,
            authorized=True,
            max_retries=0,
            now=1000,
        )
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED"):
            store.commit_step(
                conn, run_id, next_state=state, reason="fixture",
                context=ctx, current_sha=current_sha, now=1000)
        run = store.load_run(conn, run_id)
        with patch.object(repo_profile, "load_run_profile", return_value={}):
            state_machine._verification_preflight(
                conn, config, run, dict(run["context"]), lambda: 1000)
        run = store.load_run(conn, run_id)
        assert run["state"] == "VERIFYING", run["state"]
        assert run["context"].get("verification_preflight")
        return conn, run
    except Exception:
        conn.close()
        raise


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


def _exercise_gui_verify_db(root, conn, cfg, run, ctx, spec, runner):
    backend = _FakeGuiBackend(str(root / "audit.jsonl"))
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


def _bound_approval_fixture(root, runner, *, run_id, mutate_pause_ctx=None):
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.bin").write_bytes(b"mock-app-binary")
    plan = _design_plan(root / "design.json", ["c1", "c2"])
    source_digest = plan_source_digest(plan)
    sha = "a" * 40
    cfg = RunnerConfig(
        state_dir=root / "state",
        db_path=root / "runner.sqlite3",
    )
    live_spec = {
        "role": "gui-live", "strategy": "gui-live", "only_unresolved": True,
        "required": True, "read_only": False, "resources": [], "profile": None,
    }
    ctx = {
        "schema_version": 1,
        "task_snapshot": {
            "task_id": "t1", "write_paths": [], "resources": [],
            "verification": ["true"],
        },
        "verification_specs": [dict(live_spec)],
        "verification_results": {},
        "acceptance_plan_path": str(plan),
    }
    run = {
        "run_id": run_id, "task_id": "t1", "current_sha": sha,
        "repo_root": str(repo), "base_sha": sha,
    }
    conn = store.connect(root / "runner.sqlite3")
    try:
        store.create_run(
            conn,
            run_id=run_id,
            plan_id="p",
            task_id="t1",
            repo_root=str(repo),
            base_sha=sha,
            context=ctx,
            authorized=True,
            max_retries=0,
            now=1000,
        )
        runner.enqueue(lambda role, plan_data, contracts, shot: (
            [_passed_row(plan_data, contracts, "c1", shot),
             _blocked_row(plan_data, "c2")], "blocked"))
        _, outcome, _ = _exercise_gui_verify_db(
            root, conn, cfg, run, ctx,
            {"role": "gui-background", "strategy": "gui-background",
             "required": True},
            runner,
        )
        assert outcome == "done"
        assert ctx["verification_results"]["gui-background"]["verdict"] == "pass"
        record = ctx["gui_background_handoffs"]["gui-background"]
        assert record["deferred_cases"] == ["c2"]

        _, outcome, _ = _exercise_gui_verify_db(
            root, conn, cfg, run, ctx, dict(live_spec), runner)
        assert outcome == "paused_approval"
        handoff = json.loads(
            (root / "state" / "runs" / run_id / "reports"
             / "gui-live-handoff.json").read_text(encoding="utf-8"))
        if mutate_pause_ctx is not None:
            mutate_pause_ctx(ctx)
        ctx["pending_approval_step"] = "VERIFYING"
        store.commit_step(
            conn, run_id, next_state="PLAN_VALIDATED", reason="fixture",
            context=ctx, current_sha=sha, now=1000)
        store.commit_step(
            conn, run_id, next_state="PAUSED_APPROVAL",
            reason="awaiting_live_gui_authorization",
            context=ctx, pause_reason="awaiting_live_gui_authorization", now=1000)
    except Exception:
        conn.close()
        raise
    return {
        "conn": conn, "cfg": cfg, "run": run, "run_id": run_id,
        "ctx": ctx, "plan": plan, "source_digest": source_digest,
        "sha": sha, "handoff": handoff, "record": record,
        "runner": runner, "live_spec": dict(live_spec),
    }


class GuiBoundPlanApprovalRegressionTests(unittest.TestCase):
    def _approve(self, fixture):
        approved = state_machine.approve_run(
            fixture["conn"], fixture["cfg"], fixture["run_id"],
            acceptance_plan_path=fixture["handoff"]["acceptance_plan_path"],
            authorize_live_gui=True, run_now=False, now_fn=lambda: 1000)
        self.assertEqual(approved["state"], "VERIFYING")
        return store.load_run(fixture["conn"], fixture["run_id"])

    def test_design_plan_bound_handoff_approval_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            fixture = _bound_approval_fixture(
                root, runner, run_id="r-bound-approval")
            try:
                handoff = fixture["handoff"]
                bound_path = Path(runner.calls[0]["bound_path"])
                handoff_path = handoff["acceptance_plan_path"]
                self.assertEqual(handoff_path, str(bound_path))
                self.assertNotEqual(handoff_path, str(fixture["plan"]))
                # Provenance remains the original design source; the path
                # handed off for approval is the revision-bound cache.
                self.assertEqual(fixture["record"]["plan_source"], str(fixture["plan"]))
                self.assertEqual(
                    fixture["record"]["plan_digest"], fixture["source_digest"])
                self.assertEqual(fixture["record"]["plan_bound_path"], handoff_path)
                self.assertEqual(fixture["record"]["plan_bound_sha"], fixture["sha"])
                self.assertEqual(fixture["ctx"]["acceptance_plan_path"], str(fixture["plan"]))
                self.assertEqual(handoff["deferred_cases"], ["c2"])
                self.assertEqual(handoff["passed_background_cases"], ["c1"])

                run_after_approve = self._approve(fixture)
                approved_ctx = run_after_approve["context"]
                self.assertEqual(approved_ctx["acceptance_plan_path"], handoff_path)
                self.assertTrue(approved_ctx["live_gui_authorized"])

                runner.enqueue(lambda role, plan_data, contracts, shot: (
                    [_passed_row(plan_data, contracts, "c2", shot)], "pass"))
                _, outcome, _ = _exercise_gui_verify_db(
                    root, fixture["conn"], fixture["cfg"], fixture["run"],
                    approved_ctx, fixture["live_spec"], runner)
                self.assertEqual(outcome, "done")
                live_result = approved_ctx["verification_results"]["gui-live"]
                self.assertEqual(live_result["verdict"], "pass")
                self.assertFalse(any(
                    "gui_deferred_cases_plan_mismatch" in f
                    for f in live_result["findings"]))
                # CLI receives the approved revision-bound plan, not the source.
                self.assertEqual(Path(runner.calls[1]["bound_path"]), Path(handoff_path))
                merged = json.loads(
                    (root / "state" / "runs" / "r-bound-approval" / "reports"
                     / "acceptance-results.json").read_text(encoding="utf-8"))
                self.assertEqual([c["id"] for c in merged["cases"]], ["c1", "c2"])
                self.assertTrue(all(c["status"] == "passed" for c in merged["cases"]))
                # Provenance is still tracked separately after resume.
                record = approved_ctx["gui_background_handoffs"]["gui-background"]
                self.assertEqual(record["plan_source"], str(fixture["plan"]))
                self.assertEqual(record["plan_digest"], fixture["source_digest"])
                self.assertEqual(record["plan_bound_path"], handoff_path)
            finally:
                fixture["conn"].close()

    def test_approval_rejects_changed_missing_or_tampered_plan_identity(self):
        mutations = (
            ("source_changed", lambda f: _design_plan(
                f["plan"], ["c1", "c2", "c3"])),
            ("source_missing", lambda f: f["plan"].unlink()),
            ("bound_changed", lambda f: Path(
                f["handoff"]["acceptance_plan_path"]).write_text(
                    "tampered\n", encoding="utf-8")),
            ("bound_missing", lambda f: Path(
                f["handoff"]["acceptance_plan_path"]).unlink()),
        )
        for name, mutate in mutations:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                runner = _FakeGuiRunner()
                fixture = _bound_approval_fixture(
                    root, runner, run_id=f"r-reject-{name}")
                try:
                    mutate(fixture)
                    run_after_approve = self._approve(fixture)
                    _, outcome, _ = _exercise_gui_verify_db(
                        root, fixture["conn"], fixture["cfg"], fixture["run"],
                        run_after_approve["context"], fixture["live_spec"], runner)
                    self.assertEqual(outcome, "done")
                    result = run_after_approve["context"]["verification_results"]["gui-live"]
                    self.assertEqual(result["verdict"], "blocked")
                    self.assertTrue(any(
                        "gui_deferred_cases_plan_mismatch:c2" in f
                        for f in result["findings"]))
                    self.assertEqual(len(runner.calls), 1)
                finally:
                    fixture["conn"].close()

    def test_approval_rejects_changed_handoff_ownership(self):
        def mutate_ownership(ctx):
            ctx["gui_background_handoffs"]["gui-background"]["target_roles"] = [
                "gui-live-other"]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            fixture = _bound_approval_fixture(
                root, runner, run_id="r-ownership", mutate_pause_ctx=mutate_ownership)
            try:
                run_after_approve = self._approve(fixture)
                _, outcome, _ = _exercise_gui_verify_db(
                    root, fixture["conn"], fixture["cfg"], fixture["run"],
                    run_after_approve["context"], fixture["live_spec"], runner)
                self.assertEqual(outcome, "done")
                result = run_after_approve["context"]["verification_results"]["gui-live"]
                self.assertEqual(result["verdict"], "blocked")
                self.assertTrue(any(
                    "gui_deferred_cases_plan_mismatch:c2" in f
                    for f in result["findings"]))
                self.assertEqual(len(runner.calls), 1)
            finally:
                fixture["conn"].close()

    def test_bound_plan_path_without_live_authorization_still_pauses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            fixture = _bound_approval_fixture(
                root, runner, run_id="r-unapproved-bound")
            try:
                unapproved_ctx = dict(fixture["ctx"])
                unapproved_ctx.pop("live_gui_authorized", None)
                unapproved_ctx["acceptance_plan_path"] = fixture["handoff"][
                    "acceptance_plan_path"]
                _, outcome, reason = _exercise_gui_verify_db(
                    root, fixture["conn"], fixture["cfg"], fixture["run"],
                    unapproved_ctx, fixture["live_spec"], runner)
                self.assertEqual(
                    (outcome, reason),
                    ("paused_approval", "awaiting_live_gui_authorization"))
                self.assertNotIn(
                    "gui-live", unapproved_ctx.get("verification_results") or {})
                self.assertEqual(len(runner.calls), 1)
            finally:
                fixture["conn"].close()


class GuiMultiPlanDeferredRegressionTests(unittest.TestCase):
    def test_independent_live_role_not_blocked_by_other_plan_deferral(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = _design_plan(root / "plan-a.json", ["c1", "c2"])
            plan_b = _design_plan(root / "plan-b.json", ["b1"])
            ctx = {
                "task_snapshot": {},
                "verification_results": {},
                "verification_specs": [
                    {"role": "gui-live-b", "strategy": "gui-live",
                     "only_unresolved": True, "required": True,
                     "read_only": False, "resources": [], "profile": None,
                     "acceptance_plan_path": str(plan_b)},
                    {"role": "gui-live-a", "strategy": "gui-live",
                     "only_unresolved": True, "required": True,
                     "read_only": False, "resources": [], "profile": None,
                     "acceptance_plan_path": str(plan_a)},
                ],
                "live_gui_authorized": True,
            }
            runner = _FakeGuiRunner()
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "c1", shot),
                 _blocked_row(plan_data, "c2")], "blocked"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-background", "strategy": "gui-background",
                 "required": True, "acceptance_plan_path": str(plan_a)},
                runner, run_id="r-multi-bg",
            )
            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["verification_results"]["gui-background"]["verdict"], "pass")
            self.assertEqual(ctx["gui_deferred_cases"], ["c2"])
            bg_a_bound = ctx["gui_bound_acceptance_plan_path"]
            handoff_a = ctx["gui_background_handoffs"]["gui-background"]
            self.assertEqual(handoff_a["deferred_cases"], ["c2"])
            self.assertEqual(handoff_a["target_roles"], ["gui-live-a"])

            # Plan B's live role must run on its own plan without inheriting A's
            # deferred obligation or A's passed evidence.
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "b1", shot)], "pass"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-live-b", "strategy": "gui-live",
                 "only_unresolved": True, "required": True,
                 "acceptance_plan_path": str(plan_b)},
                runner, run_id="r-multi-live-b",
            )
            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["verification_results"]["gui-live-b"]["verdict"], "pass")
            self.assertEqual(
                [c["id"] for c in runner.calls[-1]["bound_plan"]["cases"]],
                ["b1"])
            merged_b = json.loads(
                (root / "state" / "runs" / "r-multi-live-b" / "reports"
                 / f"gui-{gui_backends.gui_role_token('gui-live-b')}-checked-acceptance-results.json").read_text(encoding="utf-8"))
            self.assertEqual([c["id"] for c in merged_b["cases"]], ["b1"])
            # A's pending obligation remains attributed and un-dropped.
            self.assertEqual(ctx["gui_deferred_cases"], ["c2"])
            self.assertEqual(
                ctx["gui_background_handoffs"]["gui-background"]["deferred_cases"],
                ["c2"])

            # The actual owner still reuses its bound artifact and deferred case.
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "c2", shot)], "pass"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-live-a", "strategy": "gui-live",
                 "only_unresolved": True, "required": True,
                 "acceptance_plan_path": str(plan_a)},
                runner, run_id="r-multi-live-a",
            )
            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["verification_results"]["gui-live-a"]["verdict"], "pass")
            self.assertEqual(str(runner.calls[-1]["bound_path"]), bg_a_bound)
            merged_a = json.loads(
                (root / "state" / "runs" / "r-multi-live-a" / "reports"
                 / f"gui-{gui_backends.gui_role_token('gui-live-a')}-checked-acceptance-results.json").read_text(encoding="utf-8"))
            self.assertEqual([c["id"] for c in merged_a["cases"]], ["c1", "c2"])
            self.assertTrue(all(c["status"] == "passed" for c in merged_a["cases"]))

    def test_changed_plan_blocks_attributed_owner_but_not_other_plan_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = _design_plan(root / "plan-a.json", ["c1", "c2"])
            plan_b = _design_plan(root / "plan-b.json", ["b1"])
            ctx = {
                "task_snapshot": {},
                "verification_results": {},
                "verification_specs": [
                    {"role": "gui-live-a", "strategy": "gui-live",
                     "only_unresolved": True, "required": True,
                     "read_only": False, "resources": [], "profile": None,
                     "acceptance_plan_path": str(plan_a)},
                    {"role": "gui-live-b", "strategy": "gui-live",
                     "only_unresolved": True, "required": True,
                     "read_only": False, "resources": [], "profile": None,
                     "acceptance_plan_path": str(plan_b)},
                ],
                "live_gui_authorized": True,
            }
            runner = _FakeGuiRunner()
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "c1", shot),
                 _blocked_row(plan_data, "c2")], "blocked"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-background", "strategy": "gui-background",
                 "required": True, "acceptance_plan_path": str(plan_a)},
                runner, run_id="r-mismatch-bg",
            )
            self.assertEqual(outcome, "done")

            _design_plan(plan_a, ["c1", "c2", "c3"])
            calls_before = len(runner.calls)
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-live-a", "strategy": "gui-live",
                 "only_unresolved": True, "required": True,
                 "acceptance_plan_path": str(plan_a)},
                runner, run_id="r-mismatch-live-a",
            )
            self.assertEqual(outcome, "done")
            blocked = ctx["verification_results"]["gui-live-a"]
            self.assertEqual(blocked["verdict"], "blocked")
            self.assertTrue(any(
                "gui_deferred_cases_plan_mismatch:c2" in f
                for f in blocked["findings"]))
            self.assertEqual(len(runner.calls), calls_before)

            # B remains independent and runs even though A's plan changed and
            # A's role is now blocked.
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "b1", shot)], "pass"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-live-b", "strategy": "gui-live",
                 "only_unresolved": True, "required": True,
                 "acceptance_plan_path": str(plan_b)},
                runner, run_id="r-mismatch-live-b",
            )
            self.assertEqual(outcome, "done")
            self.assertEqual(ctx["verification_results"]["gui-live-b"]["verdict"], "pass")


class GuiHandoffAttributionRegressionTests(unittest.TestCase):
    def test_live_skip_uses_attributed_background_results_not_another_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = _design_plan(root / "plan-a.json", ["c1"])
            plan_b = _design_plan(root / "plan-b.json", ["b1"])
            ctx = {
                "task_snapshot": {},
                "verification_results": {},
                "verification_specs": [
                    {"role": "gui-live-a", "strategy": "gui-live",
                     "only_unresolved": True, "required": True,
                     "read_only": False, "resources": [], "profile": None,
                     "acceptance_plan_path": str(plan_a)},
                    {"role": "gui-live-b", "strategy": "gui-live",
                     "only_unresolved": True, "required": True,
                     "read_only": False, "resources": [], "profile": None,
                     "acceptance_plan_path": str(plan_b)},
                ],
                "live_gui_authorized": True,
            }
            runner = _FakeGuiRunner()
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "c1", shot)], "pass"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-background-a", "strategy": "gui-background",
                 "required": True, "acceptance_plan_path": str(plan_a)},
                runner, run_id="r-skip-bg-a",
            )
            self.assertEqual(outcome, "done")
            bg_a_results = ctx["gui_background_handoffs"]["gui-background-a"]["results_path"]

            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_passed_row(plan_data, contracts, "b1", shot)], "pass"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-background-b", "strategy": "gui-background",
                 "required": True, "acceptance_plan_path": str(plan_b)},
                runner, run_id="r-skip-bg-b",
            )
            self.assertEqual(outcome, "done")
            bg_b_results = ctx["gui_background_handoffs"]["gui-background-b"]["results_path"]
            self.assertEqual(ctx["gui_background_results_path"], bg_b_results)
            self.assertNotEqual(bg_a_results, bg_b_results)

            calls_before = len(runner.calls)
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-live-a", "strategy": "gui-live",
                 "only_unresolved": True, "required": True,
                 "acceptance_plan_path": str(plan_a)},
                runner, run_id="r-skip-live-a",
            )
            self.assertEqual(outcome, "done")
            self.assertEqual(len(runner.calls), calls_before)
            live_result = ctx["verification_results"]["gui-live-a"]
            self.assertEqual(live_result["verdict"], "pass")
            self.assertIn(str(bg_a_results), live_result["evidence"])
            self.assertNotIn(str(bg_b_results), live_result["evidence"])
            report = (
                root / "state" / "runs" / "r-skip-live-a" / "reports"
                / f"gui-{gui_backends.gui_role_token('gui-live-a')}-report.md"
            ).read_text(encoding="utf-8")
            self.assertIn(f"background_results={bg_a_results}", report)
            self.assertNotIn(bg_b_results, report)

    def test_fresh_retry_clears_legacy_background_handoff_without_scoped_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan = _design_plan(root / "plan.json", ["c1"])
            ctx = {
                "task_snapshot": {},
                "verification_results": {},
                "acceptance_plan_path": str(plan),
                "gui_background_completed": True,
                "gui_background_results_path": "stale-results.json",
                "gui_passed_cases": {"c1": {"status": "passed"}},
                "gui_deferred_cases": ["c2"],
                "gui_background_plan_source": str(plan),
                "gui_background_plan_digest": "stale-digest",
            }
            self.assertNotIn("gui_background_handoffs", ctx)

            def transient_runner(req, config):
                return CliResult(
                    "transient_error", 1, None, None, "", "",
                    "transient backend failure", None)

            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-background", "strategy": "gui-background",
                 "required": True, "acceptance_plan_path": str(plan)},
                transient_runner, run_id="r-legacy-bg-retry",
            )
            self.assertEqual(outcome, "retry")
            self.assertFalse(ctx["gui_background_completed"])
            self.assertIsNone(ctx["gui_background_results_path"])
            self.assertEqual(ctx["gui_passed_cases"], {})
            self.assertEqual(ctx["gui_deferred_cases"], [])
            self.assertEqual(ctx.get("gui_background_handoffs") or {}, {})
            self.assertEqual(ctx["gui_background_plan_source"], str(plan))
            self.assertEqual(ctx["gui_background_plan_digest"], plan_source_digest(plan))


class GuiHandoffDecisionRegressionTests(unittest.TestCase):
    def _ambiguous_records(self, root):
        plan_a = _design_plan(root / "plan-a.json", ["c1"])
        plan_b = _design_plan(root / "plan-b.json", ["b1"])
        record_a = {
            "role": "gui-background-a",
            "plan_source": str(plan_a),
            "plan_digest": plan_source_digest(plan_a),
            "completed": True,
            "failed": False,
            "results_path": str(root / "bg-a-results.json"),
            "passed_cases": {"c1": {"status": "passed"}},
            "deferred_cases": [],
            "target_roles": ["gui-live"],
        }
        record_b = {
            "role": "gui-background-b",
            "plan_source": str(plan_b),
            "plan_digest": plan_source_digest(plan_b),
            "completed": True,
            "failed": False,
            "results_path": str(root / "bg-b-results.json"),
            "passed_cases": {},
            "deferred_cases": ["b1"],
            "target_roles": ["gui-live"],
        }
        return record_a, record_b

    def test_ambiguous_same_role_handoffs_never_skip_or_pass_in_either_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            record_a, record_b = self._ambiguous_records(root)
            spec = {"role": "gui-live", "strategy": "gui-live"}
            for order, (first, second) in enumerate((
                (record_a, record_b),
                (record_b, record_a),
            )):
                with self.subTest(order=order):
                    ctx = {
                        "task_snapshot": {},
                        "verification_results": {},
                        "verification_specs": [
                            {"role": "gui-live", "strategy": "gui-live"}],
                        "live_gui_authorized": True,
                        "gui_background_handoffs": {
                            first["role"]: first,
                            second["role"]: second,
                        },
                    }
                    view = gui_mod._live_handoff_view(ctx, spec, repo_root=root)
                    self.assertEqual(view["decision"], "ambiguous")
                    self.assertEqual(view["ambiguity_reason"], (
                        "gui_ambiguous_background_handoff:"
                        f"plans={','.join(sorted([str(root / 'plan-a.json'), str(root / 'plan-b.json')]))}"
                        ";deferred=b1"))
                    self.assertFalse(view["matches_background"])
                    self.assertFalse(skip_live_after_background(ctx, spec, repo_root=root))
                    self.assertFalse(reuse_background_cases(ctx, spec, repo_root=root))

                    runner = _FakeGuiRunner()
                    _, outcome, _ = _exercise_gui_verify(
                        root, ctx, spec, runner, run_id=f"r-ambiguous-{order}")
                    self.assertEqual(outcome, "done")
                    result = ctx["verification_results"]["gui-live"]
                    self.assertEqual(result["verdict"], "blocked")
                    self.assertTrue(any("ambiguous" in f for f in result["findings"]))
                    self.assertTrue(any("b1" in f for f in result["findings"]))
                    self.assertEqual(runner.calls, [])

    def test_unrelated_live_role_and_explicit_plan_are_not_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = _design_plan(root / "plan-a.json", ["c1"])
            plan_b = _design_plan(root / "plan-b.json", ["b1"])
            record_a = {
                "role": "gui-background-a",
                "plan_source": str(plan_a),
                "plan_digest": plan_source_digest(plan_a),
                "completed": True,
                "results_path": str(root / "bg-a-results.json"),
                "passed_cases": {"c1": {"status": "passed"}},
                "deferred_cases": [],
                "target_roles": ["gui-live-a"],
            }
            record_b = {
                "role": "gui-background-b",
                "plan_source": str(plan_b),
                "plan_digest": plan_source_digest(plan_b),
                "completed": True,
                "results_path": str(root / "bg-b-results.json"),
                "passed_cases": {},
                "deferred_cases": ["b1"],
                "target_roles": ["gui-live-b"],
            }
            for order, (first, second) in enumerate((
                (record_a, record_b),
                (record_b, record_a),
            )):
                with self.subTest(order=order):
                    ctx = {
                        "verification_results": {},
                        "verification_specs": [
                            {"role": "gui-live-a", "strategy": "gui-live",
                             "acceptance_plan_path": str(plan_a)},
                            {"role": "gui-live-b", "strategy": "gui-live",
                             "acceptance_plan_path": str(plan_b)},
                        ],
                        "gui_background_handoffs": {
                            first["role"]: first,
                            second["role"]: second,
                        },
                    }
                    spec_a = {"role": "gui-live-a", "strategy": "gui-live",
                              "acceptance_plan_path": str(plan_a)}
                    view = gui_mod._live_handoff_view(ctx, spec_a, repo_root=root)
                    self.assertEqual(view["decision"], "unique")
                    self.assertIs(view["selected_record"], record_a)
                    self.assertTrue(skip_live_after_background(ctx, spec_a, repo_root=root))
                    self.assertTrue(reuse_background_cases(ctx, spec_a, repo_root=root))

    def test_explicit_plan_matches_only_one_but_preserves_other_pending_obligation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            record_a, record_b = self._ambiguous_records(root)
            plan_a = Path(record_a["plan_source"])
            ctx = {
                "task_snapshot": {},
                "verification_results": {},
                "verification_specs": [
                    {"role": "gui-live", "strategy": "gui-live",
                     "acceptance_plan_path": str(plan_a)}],
                "live_gui_authorized": True,
                "gui_background_handoffs": {
                    record_b["role"]: record_b,
                    record_a["role"]: record_a,
                },
            }
            spec = {"role": "gui-live", "strategy": "gui-live",
                    "acceptance_plan_path": str(plan_a)}
            view = gui_mod._live_handoff_view(ctx, spec, repo_root=root)
            self.assertNotEqual(view["decision"], "ambiguous")
            self.assertIs(view["selected_record"], record_a)
            self.assertEqual(view["mismatch_deferred"], ["b1"])
            self.assertFalse(skip_live_after_background(ctx, spec, repo_root=root))
            self.assertFalse(reuse_background_cases(ctx, spec, repo_root=root))

            runner = _FakeGuiRunner()
            _, outcome, _ = _exercise_gui_verify(
                root, ctx, spec, runner, run_id="r-explicit-one")
            self.assertEqual(outcome, "done")
            result = ctx["verification_results"]["gui-live"]
            self.assertEqual(result["verdict"], "blocked")
            self.assertTrue(any(
                "gui_deferred_cases_plan_mismatch:b1" in f
                for f in result["findings"]))
            self.assertFalse(any("ambiguous" in f for f in result["findings"]))
            self.assertEqual(runner.calls, [])

    def test_explicit_plan_matching_only_one_with_no_pending_obligation_can_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = _design_plan(root / "plan-a.json", ["c1"])
            plan_b = _design_plan(root / "plan-b.json", ["b1"])
            record_a = {
                "role": "gui-background-a",
                "plan_source": str(plan_a),
                "plan_digest": plan_source_digest(plan_a),
                "completed": True,
                "results_path": str(root / "bg-a-results.json"),
                "passed_cases": {"c1": {"status": "passed"}},
                "deferred_cases": [],
                "target_roles": ["gui-live"],
            }
            record_b = {
                "role": "gui-background-b",
                "plan_source": str(plan_b),
                "plan_digest": plan_source_digest(plan_b),
                "completed": True,
                "results_path": str(root / "bg-b-results.json"),
                "passed_cases": {"b1": {"status": "passed"}},
                "deferred_cases": [],
                "target_roles": ["gui-live"],
            }
            ctx = {
                "verification_results": {},
                "verification_specs": [
                    {"role": "gui-live", "strategy": "gui-live",
                     "acceptance_plan_path": str(plan_a)}],
                "gui_background_handoffs": {
                    record_b["role"]: record_b,
                    record_a["role"]: record_a,
                },
            }
            spec = {"role": "gui-live", "strategy": "gui-live",
                    "acceptance_plan_path": str(plan_a)}
            view = gui_mod._live_handoff_view(ctx, spec, repo_root=root)
            self.assertEqual(view["decision"], "unique")
            self.assertIs(view["selected_record"], record_a)
            self.assertTrue(skip_live_after_background(ctx, spec, repo_root=root))

    def test_background_deferral_rejected_when_pending_live_role_is_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plan_a = _design_plan(root / "plan-a.json", ["c1"])
            plan_b = _design_plan(root / "plan-b.json", ["b1"])
            ctx = {
                "task_snapshot": {},
                "verification_results": {},
                "verification_specs": [
                    {"role": "gui-live", "strategy": "gui-live",
                     "only_unresolved": True, "required": True}],
                "gui_background_handoffs": {
                    "gui-background-a": {
                        "role": "gui-background-a",
                        "plan_source": str(plan_a),
                        "plan_digest": plan_source_digest(plan_a),
                        "completed": True,
                        "failed": False,
                        "results_path": str(root / "bg-a-results.json"),
                        "passed_cases": {"c1": {"status": "passed"}},
                        "deferred_cases": [],
                        "target_roles": ["gui-live"],
                    },
                },
            }
            runner = _FakeGuiRunner()
            runner.enqueue(lambda role, plan_data, contracts, shot: (
                [_blocked_row(plan_data, "b1")], "blocked"))
            _, outcome, _ = _exercise_gui_verify(
                root, ctx,
                {"role": "gui-background-b", "strategy": "gui-background",
                 "required": True, "acceptance_plan_path": str(plan_b)},
                runner, run_id="r-bg-ambiguous-defer",
            )
            self.assertEqual(outcome, "done")
            result = ctx["verification_results"]["gui-background-b"]
            self.assertEqual(result["verdict"], "blocked")
            self.assertTrue(any(
                "gui_cases_unresolved_in_background:b1" in f
                for f in result["findings"]))
            self.assertEqual(
                ctx["gui_background_handoffs"]["gui-background-b"]["deferred_cases"],
                ["b1"])
            self.assertEqual(
                ctx["gui_background_handoffs"]["gui-background-b"]["target_roles"],
                ["gui-live"])

    def test_scoped_owner_deferred_cases_without_plan_blocked_not_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ctx = {
                "task_snapshot": {},
                "verification_results": {},
                "verification_specs": [
                    {"role": "gui-live", "strategy": "gui-live"}],
                "live_gui_authorized": True,
                "gui_background_handoffs": {
                    "gui-background": {
                        "role": "gui-background",
                        "plan_source": None,
                        "plan_digest": None,
                        "completed": True,
                        "failed": False,
                        "results_path": None,
                        "passed_cases": {},
                        "deferred_cases": ["b1"],
                        "target_roles": ["gui-live"],
                    },
                },
            }
            runner = _FakeGuiRunner()
            _, outcome, _ = _exercise_gui_verify(
                root, ctx, {"role": "gui-live", "strategy": "gui-live"},
                runner, run_id="r-scoped-no-plan-deferred")
            self.assertEqual(outcome, "done")
            result = ctx["verification_results"]["gui-live"]
            self.assertEqual(result["verdict"], "blocked")
            self.assertTrue(any(
                "gui_deferred_cases_without_acceptance_plan:b1" in f
                for f in result["findings"]))
            self.assertEqual(runner.calls, [])


class GuiLiveLeaseRegressionTests(unittest.TestCase):
    def test_changed_plan_after_skip_selection_acquires_foreground_lease(self):
        self._test_plan_change(pin_plan=False)

    def test_pinned_plan_change_on_live_redispatch_blocks_before_foreground(self):
        self._test_plan_change(pin_plan=True)

    def _test_plan_change(self, pin_plan):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, base_sha, sha = _candidate_git_repo(root)
            plan = _design_plan(root / "plan.json", ["c1"])
            ctx = {
                "task_snapshot": {
                    "task_id": "t1", "write_paths": [], "resources": [],
                    "verification": ["true"],
                },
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
            if not pin_plan:
                ctx.pop("acceptance_plan_path")
            _persist_background_passes(root, ctx, sha)
            config = RunnerConfig(state_dir=root / "state", db_path=root / "runner.sqlite3")
            conn, run = _real_verifying_run(
                root, repo, base_sha, sha, ctx,
                run_id="r-changed-plan", config=config)
            try:
                observed = {}

                class _StopAtPrepare:
                    name = "mock-gui"

                    def prepare_session(self, *args, **kwargs):
                        observed["prepare_calls"] = observed.get("prepare_calls", 0) + 1
                        observed["lease_rows"] = conn.execute(
                            "SELECT resource_key, run_id FROM resource_leases "
                            "WHERE run_id=? AND expires_at>?",
                            ("r-changed-plan", 1000),
                        ).fetchall()
                        observed["source_plan_cases"] = [
                            c["id"] for c in json.loads(plan.read_text(encoding="utf-8"))["cases"]
                        ]
                        raise RuntimeError("stop_at_prepare")

                backend = _StopAtPrepare()
                original = verifiers.run_specialized_verifier
                original_skip = state_machine.verifiers.skip_live_after_background
                observed["initial_skip"] = []

                def wrapped_skip(*args, **kwargs):
                    value = original_skip(*args, **kwargs)
                    observed["initial_skip"].append(value)
                    return value

                def mutate_plan_then_run(conn_arg, config_arg, run_arg, ctx_arg, spec_arg, **kwargs):
                    _design_plan(plan, ["c1", "c2"])
                    return original(conn_arg, config_arg, run_arg, ctx_arg, spec_arg, **kwargs)

                with (
                    patch.object(repo_profile, "load_run_profile", return_value={}),
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(
                        backend, SimpleNamespace(
                            ready=True, reason="", next_step=None, details={}), None)),
                    patch.object(state_machine.verifiers, "skip_live_after_background",
                                 side_effect=wrapped_skip),
                    patch.object(state_machine.verifiers, "run_specialized_verifier",
                                 side_effect=mutate_plan_then_run),
                    patch.object(state_machine.store, "acquire_leases",
                                 wraps=store.acquire_leases) as acquire,
                ):
                    result = state_machine._handle_verifying(conn, config, run, lambda: 1000)
                    self.assertEqual(result["state"], "VERIFYING")
                    self.assertEqual(result["context"]["gui_live_lease_retry_role"], "gui-live")
                    if pin_plan:
                        stopped = state_machine._handle_verifying(conn, config, result, lambda: 1001)
                        self.assertEqual(stopped["state"], "BLOCKED")
                        self.assertEqual(observed.get("initial_skip"), [True])
                        self.assertNotIn("prepare_calls", observed)
                        acquire.assert_not_called()
                        return
                    with self.assertRaisesRegex(RuntimeError, "stop_at_prepare"):
                        state_machine._handle_verifying(conn, config, result, lambda: 1001)
                self.assertEqual(observed.get("prepare_calls"), 1)
                self.assertEqual(observed.get("initial_skip"), [True])
                self.assertEqual(observed.get("source_plan_cases"), ["c1", "c2"])
                self.assertEqual(acquire.call_count, 1)
                self.assertEqual(
                    [tuple(row) for row in observed.get("lease_rows", [])],
                    [("res:os:foreground-focus", "r-changed-plan")])
                self.assertEqual(
                    conn.execute(
                        "SELECT count(*) FROM resource_leases WHERE run_id=?",
                        ("r-changed-plan",)).fetchone()[0],
                    0)
            finally:
                conn.close()

    def test_vm_capacity_fallback_preserves_overlapping_task_leases_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, base_sha, sha = _candidate_git_repo(root)
            plan = _design_plan(root / "plan.json", ["c1"])
            task = {
                "task_id": "t1",
                "write_paths": ["src/app.py"],
                "resources": ["os:foreground-focus"],
                "verification": ["true"],
            }
            ctx = {
                "task_snapshot": task,
                "verification_specs": [{
                    "role": "gui-live", "strategy": "gui-live",
                    "read_only": False,
                    "resources": ["os:foreground-focus", "device"],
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
            conn, run = _real_verifying_run(
                root, repo, base_sha, sha, ctx,
                run_id="r-vm-failure", config=config)
            try:
                task_keys = store.build_resource_keys(
                    str(repo), task["write_paths"], task["resources"])
                ok, _ = store.acquire_leases(
                    conn, run_id="r-vm-failure", owner_step="EXECUTING",
                    resource_keys=task_keys, now=1000,
                    ttl_sec=config.default_lease_ttl_sec)
                self.assertTrue(ok)
                observed = {}

                class _StopAtPrepare:
                    name = "mock-gui"

                    def prepare_session(self, config_arg, *args, **kwargs):
                        observed["guard"] = config_arg.verifier_lease_guard
                        observed["leases_at_prepare"] = sorted(
                            (row[0], row[1]) for row in conn.execute(
                                "SELECT resource_key, run_id FROM resource_leases "
                                "WHERE run_id=? AND expires_at>?",
                                ("r-vm-failure", 1000)))
                        raise RuntimeError("stop_at_prepare")

                original = verifiers.run_specialized_verifier

                def mutate_plan_then_run(conn_arg, config_arg, run_arg, ctx_arg, spec_arg, **kwargs):
                    _design_plan(plan, ["c1", "c2"])
                    return original(conn_arg, config_arg, run_arg, ctx_arg, spec_arg, **kwargs)

                with patch.dict(os.environ, OMB_VM_CAPACITY="1"), (
                    patch.object(repo_profile, "load_run_profile", return_value={})
                ), (
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(
                        _StopAtPrepare(), SimpleNamespace(
                            ready=True, reason="", next_step=None, details={}), None))
                ), (
                    patch.object(state_machine.verifiers, "run_specialized_verifier",
                                 side_effect=mutate_plan_then_run)
                ):
                    with self.assertRaisesRegex(RuntimeError, "stop_at_prepare"):
                        state_machine._handle_verifying(conn, config, run, lambda: 1000)
                self.assertIsNotNone(observed.get("guard"))
                self.assertEqual(
                    observed.get("leases_at_prepare"),
                    sorted((key, "r-vm-failure") for key in task_keys + ["res:device"]))
                self.assertEqual(
                    sorted(row[0] for row in conn.execute(
                        "SELECT resource_key FROM resource_leases WHERE run_id=?",
                        ("r-vm-failure",))),
                    sorted(task_keys))
            finally:
                conn.close()

    def test_vm_capacity_transient_retry_keeps_task_lease_renewable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, base_sha, sha = _candidate_git_repo(root)
            plan = _design_plan(root / "plan.json", ["c1"])
            task = {
                "task_id": "t1",
                "write_paths": ["src/app.py"],
                "resources": ["os:foreground-focus"],
                "verification": ["true"],
            }
            ctx = {
                "task_snapshot": task,
                "verification_specs": [{
                    "role": "gui-live", "strategy": "gui-live",
                    "read_only": False,
                    "resources": ["os:foreground-focus", "device"],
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
            conn, run = _real_verifying_run(
                root, repo, base_sha, sha, ctx,
                run_id="r-vm-retry", config=config)
            try:
                store.claim_run_owner(conn, "r-vm-retry", pid=os.getpid(), now=1000)
                run = store.load_run(conn, "r-vm-retry")
                task_keys = store.build_resource_keys(
                    str(repo), task["write_paths"], task["resources"])
                ok, _ = store.acquire_leases(
                    conn, run_id="r-vm-retry", owner_step="EXECUTING",
                    resource_keys=task_keys, now=1000,
                    ttl_sec=config.default_lease_ttl_sec)
                self.assertTrue(ok)

                class _PreparedBackend:
                    name = "mock-gui"

                    def prepare_session(self, *args, **kwargs):
                        return SimpleNamespace(
                            env_overrides=(),
                            audit_log_path=str(root / "audit.jsonl"))

                    def build_tool_instructions(self, *args, **kwargs):
                        return ""

                original = verifiers.run_specialized_verifier

                def mutate_plan_then_run(conn_arg, config_arg, run_arg, ctx_arg, spec_arg, **kwargs):
                    _design_plan(plan, ["c1", "c2"])
                    return original(conn_arg, config_arg, run_arg, ctx_arg, spec_arg, **kwargs)

                with patch.dict(os.environ, OMB_VM_CAPACITY="1"), (
                    patch.object(repo_profile, "load_run_profile", return_value={})
                ), (
                    patch.object(gui_backends, "resolve_gui_backend", return_value=(
                        _PreparedBackend(), SimpleNamespace(
                            ready=True, reason="", next_step=None, details={}), None))
                ), (
                    patch.object(gui_mod._pkg(), "_capture_diff_bundle",
                                 return_value={"changed_files": []})
                ), (
                    patch.object(gui_mod._pkg(), "_snapshot_worktree_files", return_value={})
                ), (
                    patch.object(gui_backends, "probe_frontmost_app", return_value={})
                ), (
                    patch.object(gui_mod._pkg(), "run_cli",
                                 return_value=CliResult(
                                     "transient_error", 1, None, None, "", "",
                                     "transient backend failure", None))
                ), (
                    patch.object(state_machine.verifiers, "run_specialized_verifier",
                                 side_effect=mutate_plan_then_run)
                ):
                    result = state_machine._handle_verifying(
                        conn, config, run, lambda: 1000)
                self.assertEqual(result["state"], "VERIFYING")
                self.assertEqual(
                    sorted(row[0] for row in conn.execute(
                        "SELECT resource_key FROM resource_leases WHERE run_id=?",
                        ("r-vm-retry",))),
                    sorted(task_keys))
                self.assertTrue(store.renew_run_leases(
                    conn, "r-vm-retry", task_keys, now=1001, pid=os.getpid(),
                    ttl_sec=config.default_lease_ttl_sec, state="VERIFYING"))
            finally:
                conn.close()


class GuiPlanSourceLifecycleRegressionTests(unittest.TestCase):
    def _approve_bound(self, fixture, acceptance_plan_path=None):
        approved = state_machine.approve_run(
            fixture["conn"], fixture["cfg"], fixture["run_id"],
            acceptance_plan_path=(
                acceptance_plan_path
                if acceptance_plan_path is not None
                else fixture["handoff"]["acceptance_plan_path"]),
            authorize_live_gui=True, run_now=False, now_fn=lambda: 1000)
        self.assertEqual(approved["state"], "VERIFYING")
        return store.load_run(fixture["conn"], fixture["run_id"])

    def _to_fix_loop(self, fixture):
        conn = fixture["conn"]
        run_id = fixture["run_id"]
        run = store.load_run(conn, run_id)
        store.commit_step(
            conn, run_id, next_state="GATING", reason="fixture_gate",
            context=run["context"], current_sha=run["current_sha"], now=1000)
        run = store.load_run(conn, run_id)
        store.commit_step(
            conn, run_id, next_state="FIX_LOOP", reason="fixture_fix",
            context=run["context"], current_sha=run["current_sha"], now=1000)
        run = store.load_run(conn, run_id)
        state_machine._handle_fix_loop(conn, fixture["cfg"], run, lambda: 1000)
        return store.load_run(conn, run_id)

    def _pass_all(self, runner):
        runner.enqueue(lambda role, plan_data, contracts, shot: (
            [_passed_row(plan_data, contracts, case["id"], shot)
             for case in plan_data["cases"]],
            "pass",
        ))

    def test_fix_loop_restores_original_source_and_binds_added_required_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            fixture = _bound_approval_fixture(
                root, runner, run_id="r-fix-origin")
            try:
                approved = self._approve_bound(fixture)
                self.assertEqual(
                    approved["context"]["acceptance_plan_path"],
                    fixture["handoff"]["acceptance_plan_path"])
                after_fix = self._to_fix_loop(fixture)
                self.assertEqual(
                    after_fix["context"]["acceptance_plan_path"],
                    str(fixture["plan"]))
                self.assertIsNone(
                    after_fix["context"]["gui_background_plan_source"])
                # A new candidate adds a required case to the original source.
                _design_plan(fixture["plan"], ["c1", "c2", "c3"])
                new_sha = "b" * 40
                run = dict(fixture["run"], current_sha=new_sha)
                self._pass_all(runner)
                _, outcome, _ = _exercise_gui_verify_db(
                    root, fixture["conn"], fixture["cfg"], run,
                    after_fix["context"],
                    {"role": "gui-background", "strategy": "gui-background",
                     "required": True},
                    runner)
                self.assertEqual(outcome, "done")
                self.assertEqual(
                    runner.calls[-1]["bound_plan"]["revision"], new_sha)
                self.assertEqual(
                    [case["id"] for case in runner.calls[-1]["bound_plan"]["cases"]],
                    ["c1", "c2", "c3"])
            finally:
                fixture["conn"].close()

    def test_fix_loop_keeps_distinct_explicitly_supplied_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            fixture = _bound_approval_fixture(
                root, runner, run_id="r-fix-explicit")
            try:
                explicit = _design_plan(
                    root / "explicit-plan.json", ["x1", "x2"])
                approved = self._approve_bound(
                    fixture, acceptance_plan_path=str(explicit))
                self.assertEqual(
                    approved["context"]["acceptance_plan_path"],
                    str(explicit.resolve()))
                after_fix = self._to_fix_loop(fixture)
                self.assertEqual(
                    after_fix["context"]["acceptance_plan_path"],
                    str(explicit.resolve()))
                _design_plan(explicit, ["x1", "x2", "x3"])
                new_sha = "c" * 40
                run = dict(fixture["run"], current_sha=new_sha)
                self._pass_all(runner)
                _, outcome, _ = _exercise_gui_verify_db(
                    root, fixture["conn"], fixture["cfg"], run,
                    after_fix["context"],
                    {"role": "gui-background", "strategy": "gui-background",
                     "required": True},
                    runner)
                self.assertEqual(outcome, "done")
                self.assertEqual(
                    runner.calls[-1]["bound_plan"]["revision"], new_sha)
                self.assertEqual(
                    [case["id"] for case in runner.calls[-1]["bound_plan"]["cases"]],
                    ["x1", "x2", "x3"])
            finally:
                fixture["conn"].close()

    def _approve_and_clear_deferred(self, fixture):
        approved = self._approve_bound(fixture)
        ctx = dict(approved["context"])
        for record in (ctx.get("gui_background_handoffs") or {}).values():
            if isinstance(record, dict):
                record["deferred_cases"] = []
                record["failed"] = False
        ctx["gui_deferred_cases"] = []
        store.commit_step(
            fixture["conn"], fixture["run_id"], next_state="VERIFYING",
            reason="fixture_clear_deferred", context=ctx,
            current_sha=approved["current_sha"], now=1000)
        return store.load_run(fixture["conn"], fixture["run_id"])

    def _alter_bound_plan_valid_json(self, fixture):
        bound = Path(fixture["handoff"]["acceptance_plan_path"])
        data = json.loads(bound.read_text(encoding="utf-8"))
        data["cases"] = data["cases"][:1]
        bound.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def test_approval_of_altered_or_missing_source_or_bound_fails_closed_before_live(self):
        mutations = (
            ("source_altered_valid_json", lambda f: _design_plan(
                f["plan"], ["c1", "c2", "c3"])),
            ("source_missing", lambda f: f["plan"].unlink()),
            ("bound_altered_valid_json", self._alter_bound_plan_valid_json),
        )
        for name, mutate in mutations:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                runner = _FakeGuiRunner()
                fixture = _bound_approval_fixture(
                    root, runner, run_id=f"r-approval-invalid-{name}")
                try:
                    mutate(fixture)
                    approved = self._approve_and_clear_deferred(fixture)
                    self._pass_all(runner)
                    calls_before = len(runner.calls)
                    _, outcome, _ = _exercise_gui_verify_db(
                        root, fixture["conn"], fixture["cfg"], fixture["run"],
                        approved["context"], fixture["live_spec"], runner)
                    self.assertEqual(outcome, "done")
                    result = approved["context"]["verification_results"]["gui-live"]
                    self.assertEqual(result["verdict"], "blocked")
                    self.assertEqual(len(runner.calls), calls_before)
                finally:
                    fixture["conn"].close()

    def test_altered_or_missing_source_or_bound_after_approval_fails_closed_on_resume(self):
        mutations = (
            ("source_altered_valid_json", lambda f: _design_plan(
                f["plan"], ["c1", "c2", "c3"])),
            ("source_missing", lambda f: f["plan"].unlink()),
            ("bound_altered_valid_json", self._alter_bound_plan_valid_json),
        )
        for name, mutate in mutations:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                runner = _FakeGuiRunner()
                fixture = _bound_approval_fixture(
                    root, runner, run_id=f"r-resume-invalid-{name}")
                try:
                    approved = self._approve_and_clear_deferred(fixture)
                    mutate(fixture)
                    self._pass_all(runner)
                    calls_before = len(runner.calls)
                    _, outcome, _ = _exercise_gui_verify_db(
                        root, fixture["conn"], fixture["cfg"], fixture["run"],
                        approved["context"], fixture["live_spec"], runner)
                    self.assertEqual(outcome, "done")
                    result = approved["context"]["verification_results"]["gui-live"]
                    self.assertEqual(result["verdict"], "blocked")
                    self.assertEqual(len(runner.calls), calls_before)
                finally:
                    fixture["conn"].close()

    def test_mutable_source_after_approved_skip_selection_blocks_before_foreground(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            fixture = _bound_approval_fixture(
                root, runner, run_id="r-approved-skip-mutate")
            try:
                approved = self._approve_bound(fixture)
                ctx = dict(approved["context"])
                record = ctx["gui_background_handoffs"]["gui-background"]
                record["deferred_cases"] = []
                record["failed"] = False
                record.setdefault("passed_cases", {})["c2"] = {
                    "id": "c2", "status": "passed"}
                # Seed both the cached case and the revision-bound file.
                results_path = Path(record["results_path"])
                report = json.loads(results_path.read_text())
                bound = json.loads(Path(record["plan_bound_path"]).read_text())
                case = next(row for row in bound["cases"] if row["id"] == "c2")
                report["cases"] = [row for row in report["cases"] if row["id"] != "c2"]
                report["cases"].append({**case, "revision": approved["current_sha"],
                                        "artifact_id": bound["artifact_id"], "status": "passed"})
                results_path.write_text(json.dumps(report))
                record["results_sha256"] = hashlib.sha256(results_path.read_bytes()).hexdigest()
                ctx["gui_deferred_cases"] = []
                store.commit_step(
                    fixture["conn"], fixture["run_id"], next_state="VERIFYING",
                    reason="fixture_clear_deferred", context=ctx,
                    current_sha=approved["current_sha"], now=1000)
                run = store.load_run(fixture["conn"], fixture["run_id"])
                ctx = run["context"]
                selections = []
                original_skip = gui_mod.skip_live_after_background

                def select_then_mutate(*args, **kwargs):
                    value = original_skip(*args, **kwargs)
                    selections.append(value)
                    if value:
                        _design_plan(fixture["plan"], ["c1", "c2", "c3"])
                    return value

                self._pass_all(runner)
                calls_before = len(runner.calls)
                with patch.object(
                        gui_mod, "skip_live_after_background",
                        side_effect=select_then_mutate):
                    _, outcome, _ = _exercise_gui_verify_db(
                        root, fixture["conn"], fixture["cfg"], run, ctx,
                        fixture["live_spec"], runner)
                self.assertEqual(outcome, "done")
                self.assertEqual(selections, [True])
                result = ctx["verification_results"]["gui-live"]
                self.assertEqual(result["verdict"], "blocked")
                self.assertEqual(len(runner.calls), calls_before)
            finally:
                fixture["conn"].close()

    def test_mutable_source_during_approved_live_never_records_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            fixture = _bound_approval_fixture(
                root, runner, run_id="r-approved-result-mutate")
            try:
                approved = self._approve_bound(fixture)
                ctx = approved["context"]

                def mutate_then_pass(role, plan_data, contracts, shot):
                    _design_plan(fixture["plan"], ["c1", "c2", "c3"])
                    return (
                        [_passed_row(plan_data, contracts, case["id"], shot)
                         for case in plan_data["cases"]
                         if case["id"] in contracts],
                        "pass",
                    )

                runner.enqueue(mutate_then_pass)
                calls_before = len(runner.calls)
                _, outcome, _ = _exercise_gui_verify_db(
                    root, fixture["conn"], fixture["cfg"], fixture["run"],
                    ctx, fixture["live_spec"], runner)
                self.assertEqual(outcome, "done")
                self.assertEqual(len(runner.calls), calls_before + 1)
                result = ctx["verification_results"]["gui-live"]
                self.assertEqual(result["verdict"], "blocked")
            finally:
                fixture["conn"].close()

    def test_failed_fix_loop_binding_marker_blocks_gui_external_and_gating(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            fixture = _bound_approval_fixture(
                root, runner, run_id="r-fix-marker-callers")
            try:
                self._approve_bound(fixture)
                bound = Path(fixture["handoff"]["acceptance_plan_path"])
                data = json.loads(bound.read_text(encoding="utf-8"))
                data["cases"] = data["cases"][:1]
                bound.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                after_fix = self._to_fix_loop(fixture)
                ctx = after_fix["context"]
                self.assertTrue(ctx.get("gui_approved_plan_origin_failed"))
                results_path = root / "external-results.json"
                results_path.write_text(
                    json.dumps({"revision": after_fix["current_sha"]}),
                    encoding="utf-8")
                ctx["acceptance_results_path"] = str(results_path)
                ctx["gui_results_submitted"] = True
                with patch.object(
                        verifiers.integrations, "acceptance_check",
                        return_value=(0, {"status": "ok", "result": {}}, "")) as ac:
                    _, outcome, _ = verifiers.run_specialized_verifier(
                        None, fixture["cfg"], after_fix, ctx,
                        {"role": "gui-external", "strategy": "gui-external",
                         "required": True},
                        pick_candidate_fn=None, next_attempt_fn=None,
                        now_fn=lambda: 1000)
                    self.assertEqual(outcome, "done")
                    self.assertEqual(
                        ctx["verification_results"]["gui-external"]["verdict"],
                        "blocked")
                    ac.assert_not_called()

                    gate_run = dict(
                        after_fix, context=ctx,
                        task_snapshot={"write_paths": [], "verification": []})
                    gate_ctx = gate_run["context"]
                    gate_ctx["task_snapshot"] = gate_run["task_snapshot"]
                    with (
                        patch.object(
                            state_machine.integrations, "repo_status",
                            return_value=(
                                0, {"status": "ok", "result": {
                                    "head": gate_run["current_sha"],
                                    "dirty": False, "changes": []}}, "")),
                        patch.object(
                            state_machine, "_run_plan_commands",
                            return_value=([], [])),
                        patch.object(
                            repo_profile, "load_run_profile", return_value={}),
                        patch.object(
                            state_machine, "_policy_paths", return_value=set()),
                    ):
                        gated = state_machine._handle_gating(
                            fixture["conn"], fixture["cfg"], gate_run,
                            lambda: 1000)
                    gate_summary = gated["context"]["gate_summary"]
                    failure = next(
                        entry for entry in gate_summary["failures"]
                        if entry.get("gate") == "acceptance_check")
                    self.assertEqual(
                        failure["reason"], "gui_approved_plan_identity_invalid")
                    self.assertFalse(gate_summary["passed"])
                    ac.assert_not_called()
            finally:
                fixture["conn"].close()

    def test_fix_loop_fails_closed_on_altered_or_missing_approved_binding(self):
        mutations = (
            ("bound_altered", lambda f: Path(
                f["handoff"]["acceptance_plan_path"]).write_text(
                    "{}\n", encoding="utf-8")),
            ("bound_missing", lambda f: Path(
                f["handoff"]["acceptance_plan_path"]).unlink()),
            ("source_missing", lambda f: f["plan"].unlink()),
        )
        for name, mutate in mutations:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                runner = _FakeGuiRunner()
                fixture = _bound_approval_fixture(
                    root, runner, run_id=f"r-fix-fail-{name}")
                try:
                    self._approve_bound(fixture)
                    mutate(fixture)
                    after_fix = self._to_fix_loop(fixture)
                    run = dict(fixture["run"], current_sha="d" * 40)
                    calls_before = len(runner.calls)
                    _, outcome, _ = _exercise_gui_verify_db(
                        root, fixture["conn"], fixture["cfg"], run,
                        after_fix["context"],
                        {"role": "gui-background", "strategy": "gui-background",
                         "required": True},
                        runner)
                    self.assertEqual(outcome, "done")
                    self.assertEqual(
                        after_fix["context"]["verification_results"]
                        ["gui-background"]["verdict"], "blocked")
                    self.assertEqual(len(runner.calls), calls_before)
                finally:
                    fixture["conn"].close()


class GuiPlanBindingAliasRegressionTests(unittest.TestCase):
    def test_prepare_bound_plans_distinguish_identical_sources_and_are_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            artifact = repo / "app.bin"
            artifact.write_bytes(b"background-bound-artifact")
            plan_a = _design_plan(root / "plan-a.json", ["c1", "c2"])
            plan_b = root / "plan-b.json"
            plan_b.write_bytes(plan_a.read_bytes())
            reports = root / "reports"
            reports.mkdir()
            cfg = RunnerConfig(
                state_dir=root / "state", db_path=root / "runner.sqlite3")
            artifact_id = gui_backends.compute_artifact_id(artifact)
            run = {"current_sha": "a" * 40, "repo_root": str(repo)}
            kwargs = dict(
                run=run, default_owner="owner", artifact_id=artifact_id,
                reports_dir=reports)
            path_a, _, contracts_a, err_a = _prepare_bound_acceptance_plan(
                cfg, plan_src=plan_a, **kwargs)
            path_b, _, contracts_b, err_b = _prepare_bound_acceptance_plan(
                cfg, plan_src=plan_b, **kwargs)
            path_a_repeat, _, _, err_a_repeat = _prepare_bound_acceptance_plan(
                cfg, plan_src=plan_a, **kwargs)
            self.assertIsNone(err_a)
            self.assertIsNone(err_b)
            self.assertIsNone(err_a_repeat)
            self.assertTrue(contracts_a)
            self.assertEqual(contracts_b, contracts_a)
            self.assertNotEqual(path_a, path_b)
            self.assertEqual(path_a, path_a_repeat)
            self.assertEqual(
                path_a.read_text(encoding="utf-8"),
                path_a_repeat.read_text(encoding="utf-8"))
            self.assertEqual(
                path_a.read_text(encoding="utf-8"),
                path_b.read_text(encoding="utf-8"))

    def test_identical_source_plans_in_one_report_dir_keep_both_handoffs_unique(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            (repo / "app.bin").write_bytes(b"mock-app-binary")
            plan_a = _design_plan(root / "plan-a.json", ["c1", "c2"])
            plan_b = root / "plan-b.json"
            plan_b.write_bytes(plan_a.read_bytes())
            sha = "a" * 40
            cfg = RunnerConfig(
                state_dir=root / "state", db_path=root / "runner.sqlite3")
            live_a_spec = {
                "role": "gui-live-a", "strategy": "gui-live",
                "only_unresolved": True, "required": True,
                "read_only": False, "resources": [], "profile": None,
                "acceptance_plan_path": str(plan_a),
            }
            live_b_spec = dict(
                live_a_spec, role="gui-live-b",
                acceptance_plan_path=str(plan_b))
            ctx = {
                "schema_version": 1,
                "task_snapshot": {
                    "task_id": "t1", "write_paths": [], "resources": [],
                    "verification": ["true"],
                },
                "verification_specs": [dict(live_a_spec), dict(live_b_spec)],
                "verification_results": {},
                "live_gui_authorized": True,
            }
            run = {
                "run_id": "r-identical-sources", "task_id": "t1",
                "current_sha": sha, "repo_root": str(repo), "base_sha": sha,
            }
            conn = store.connect(root / "runner.sqlite3")
            try:
                store.create_run(
                    conn, run_id=run["run_id"], plan_id="p", task_id="t1",
                    repo_root=str(repo), base_sha=sha, context=ctx,
                    authorized=True, max_retries=0, now=1000)
                runner = _FakeGuiRunner()
                for role, plan_src in (
                    ("gui-background-a", plan_a),
                    ("gui-background-b", plan_b),
                ):
                    runner.enqueue(lambda role, plan_data, contracts, shot: (
                        [_passed_row(plan_data, contracts, "c1", shot),
                         _blocked_row(plan_data, "c2")], "blocked"))
                    _, outcome, _ = _exercise_gui_verify_db(
                        root, conn, cfg, run, ctx,
                        {"role": role, "strategy": "gui-background",
                         "required": True,
                         "acceptance_plan_path": str(plan_src)},
                        runner)
                    self.assertEqual(outcome, "done")
                    self.assertEqual(
                        ctx["verification_results"][role]["verdict"], "pass")
                record_a = ctx["gui_background_handoffs"]["gui-background-a"]
                record_b = ctx["gui_background_handoffs"]["gui-background-b"]
                bound_a = record_a["plan_bound_path"]
                bound_b = record_b["plan_bound_path"]
                self.assertNotEqual(bound_a, bound_b)
                spec_a = dict(live_a_spec, acceptance_plan_path=bound_a)
                spec_b = dict(live_b_spec, acceptance_plan_path=bound_b)
                view_a = gui_mod._live_handoff_view(
                    ctx, spec_a, repo_root=repo, current_sha=sha)
                view_b = gui_mod._live_handoff_view(
                    ctx, spec_b, repo_root=repo, current_sha=sha)
                self.assertEqual(view_a["decision"], "unique")
                self.assertIs(view_a["selected_record"], record_a)
                self.assertEqual(view_b["decision"], "unique")
                self.assertIs(view_b["selected_record"], record_b)
                for spec, expected_bound in (
                    (spec_a, bound_a), (spec_b, bound_b),
                ):
                    runner.enqueue(lambda role, plan_data, contracts, shot: (
                        [_passed_row(plan_data, contracts, "c2", shot)], "pass"))
                    _, outcome, _ = _exercise_gui_verify_db(
                        root, conn, cfg, run, ctx, spec, runner)
                    self.assertEqual(outcome, "done")
                    result = ctx["verification_results"][spec["role"]]
                    self.assertEqual(result["verdict"], "pass")
                    self.assertFalse(any(
                        "gui_deferred_cases_plan_mismatch" in finding
                        for finding in result["findings"]))
                    self.assertEqual(
                        str(runner.calls[-1]["bound_path"]), expected_bound)
            finally:
                conn.close()


class GuiAutoSkipSourceRevalidationRegressionTests(unittest.TestCase):
    def _background_all_passed(self, root, runner, *, run_id):
        plan = _design_plan(root / "plan.json", ["c1"])
        live_spec = {
            "role": "gui-live", "strategy": "gui-live",
            "only_unresolved": True, "required": True,
            "read_only": False, "resources": [], "profile": None,
            "acceptance_plan_path": str(plan),
        }
        ctx = {
            "task_snapshot": {},
            "verification_results": {},
            "verification_specs": [dict(live_spec)],
            "live_gui_authorized": True,
        }
        runner.enqueue(lambda role, plan_data, contracts, shot: (
            [_passed_row(plan_data, contracts, "c1", shot)], "pass"))
        _, outcome, _ = _exercise_gui_verify(
            root, ctx,
            {"role": "gui-background", "strategy": "gui-background",
             "required": True, "acceptance_plan_path": str(plan)},
            runner, run_id=run_id)
        self.assertEqual(outcome, "done")
        self.assertEqual(
            ctx["verification_results"]["gui-background"]["verdict"], "pass")
        self.assertEqual(
            ctx["gui_background_handoffs"]["gui-background"]["deferred_cases"],
            [])
        self.assertFalse(ctx.get("acceptance_plan_path"))
        return plan, ctx, live_spec

    def _live_run(self, root):
        return {
            "run_id": "r-spec-live", "task_id": "t1",
            "current_sha": "a" * 40, "repo_root": str(root / "repo"),
        }

    def test_auto_skip_revalidates_source_after_selection_with_spec_only_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            plan, ctx, live_spec = self._background_all_passed(
                root, runner, run_id="r-spec-bg")
            original_skip = gui_mod.skip_live_after_background

            def select_then_add_required_case(*args, **kwargs):
                value = original_skip(*args, **kwargs)
                _design_plan(plan, ["c1", "c2"])
                return value

            backend = SimpleNamespace(name="mock-gui")
            cfg = RunnerConfig(
                state_dir=root / "state", db_path=root / "runner.sqlite3")
            with (
                patch.object(repo_profile, "load_run_profile", return_value={}),
                patch.object(
                    gui_backends, "resolve_gui_backend",
                    return_value=(backend, SimpleNamespace(
                        ready=True, reason="", next_step=None, details={}), None)),
                patch.object(
                    gui_mod, "skip_live_after_background",
                    side_effect=select_then_add_required_case),
                patch.object(
                    gui_mod._pkg(), "run_cli",
                    side_effect=AssertionError("foreground action executed")),
            ):
                result = gui_mod._run_gui_verify(
                    None, cfg,
                    self._live_run(root), ctx, live_spec,
                    pick_candidate_fn=lambda _ctx, _spec: {
                        "id": "mock", "executor": "opencode", "model": "mock",
                        "effort": None, "quota_group": "mock-group"},
                    next_attempt_fn=lambda _conn, _rid, _step: 1,
                    now_fn=lambda: 1000)
            self.assertEqual(result, ([], "done", None))
            live_result = ctx["verification_results"]["gui-live"]
            self.assertEqual(live_result["verdict"], "blocked")
            self.assertTrue(any(
                "gui_live_foreground_lease_unavailable" in finding
                for finding in live_result["findings"]))

    def test_unchanged_spec_only_plan_still_auto_skips_to_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            runner = _FakeGuiRunner()
            _, ctx, live_spec = self._background_all_passed(
                root, runner, run_id="r-spec-bg-ok")
            cfg = RunnerConfig(
                state_dir=root / "state", db_path=root / "runner.sqlite3")
            with patch.object(repo_profile, "load_run_profile", return_value={}):
                result = gui_mod._run_gui_verify(
                    None, cfg,
                    self._live_run(root), ctx, live_spec,
                    pick_candidate_fn=lambda _ctx, _spec: None,
                    next_attempt_fn=lambda _conn, _rid, _step: 1,
                    now_fn=lambda: 1000)
            self.assertEqual(result, ([], "done", None))
            self.assertEqual(
                ctx["verification_results"]["gui-live"]["verdict"], "pass")
            report = (
                root / "state" / "runs" / "r-spec-live" / "reports"
                / "gui-gui-live-report.md").read_text(encoding="utf-8")
            self.assertIn("gui_status=skipped_all_passed_in_background", report)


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
