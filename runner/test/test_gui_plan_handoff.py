"""Regression tests for GUI plan handoff (background -> live) and plan confinement."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from omb_runner import repo_profile
from omb_runner.verifiers import gui as gui_mod
from omb_runner.verifiers.gui import (
    _effective_plan_source,
    _has_pending_matching_gui_live,
    _prepare_bound_acceptance_plan,
    _resolve_gui_plan_source,
    reuse_background_cases,
    skip_live_after_background,
)
from omb_runner.verifiers.gui_plan import background_plan_matches_live, plan_source_digest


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


if __name__ == "__main__":
    unittest.main()
