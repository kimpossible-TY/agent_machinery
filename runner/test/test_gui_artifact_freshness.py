"""Regression tests for GUI verifier local-artifact freshness and receipts."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import config as cfg_mod, gui_backends, repo_profile, verifiers
from omb_runner.verifiers import gui as gui_verifier, gui_design as gui_design_verifier


def _write_exec(path: Path, body: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n" + body.lstrip(), encoding="utf-8")
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return str(path)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "app.bin").write_bytes(b"fake-app-binary-v1")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def _make_mock_agent_desktop(root: Path) -> str:
    return _write_exec(
        root / "mock-agent-desktop",
        """
import json, sys
args = sys.argv[1:]
if "permissions" in args:
    print(json.dumps({"ok": True, "data": {"accessibility": {"state": "granted"}, "screen_recording": {"state": "granted"}}}))
    raise SystemExit(0)
if "screenshot" in args:
    for i, tok in enumerate(args):
        if tok in ("-o", "--output") and i + 1 < len(args):
            from pathlib import Path
            p = Path(args[i + 1])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\\x89PNG\\r\\n\\x1a\\nfakepngdata")
    print(json.dumps({"ok": True, "command": "screenshot", "data": {"saved": True}}))
    raise SystemExit(0)
print(json.dumps({"ok": True, "command": args[-1] if args else "noop", "data": {"argv": args}}))
""",
    )


class GuiArtifactFreshnessUnitTest(IsolatedRunnerTestCase):
    def _setup_artifacts(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        reports = root / "reports"
        artifacts = reports / "gui-artifacts" / "gui-background"
        artifacts.mkdir(parents=True)
        return root, reports, artifacts

    def test_stale_relative_review_evidence_files_are_rejected_for_all_review_modes(self):
        _, reports, artifacts = self._setup_artifacts()
        names = ("result.log", "result.json", "result")
        for name in names:
            (artifacts / name).write_text("previous attempt", encoding="utf-8")
        before = gui_verifier._snapshot_gui_artifacts(reports)

        for mode in ("automated_test", "code_review", "document_review"):
            for name in names:
                with self.subTest(mode=mode, name=name):
                    cases = [{
                        "id": f"{mode}-{name}", "mode": mode,
                        "status": "passed", "evidence": [name],
                    }]
                    self.assertEqual(gui_verifier._verify_gui_evidence_files(cases, artifacts), [])
                    stale = gui_verifier._verify_fresh_gui_evidence_files(cases, artifacts, before)
                    self.assertEqual(stale, [f"stale_gui_evidence_file:{mode}-{name}:{name}"])

    def test_fresh_and_changed_relative_review_files_are_accepted_and_digested(self):
        _, reports, artifacts = self._setup_artifacts()
        changed = artifacts / "result.log"
        changed.write_text("previous attempt", encoding="utf-8")
        before = gui_verifier._snapshot_gui_artifacts(reports)
        changed.write_text("current attempt", encoding="utf-8")
        created_json = artifacts / "result.json"
        created_json.write_text('{"fresh": true}', encoding="utf-8")
        created_plain = artifacts / "result"
        created_plain.write_text("extensionless fresh", encoding="utf-8")

        for mode in ("automated_test", "code_review", "document_review"):
            with self.subTest(mode=mode):
                cases = [{
                    "id": f"fresh-{mode}", "mode": mode, "status": "passed",
                    "evidence": ["result.log", "result.json", "result"],
                }]
                self.assertEqual(gui_verifier._verify_gui_evidence_files(cases, artifacts), [])
                self.assertEqual(gui_verifier._verify_fresh_gui_evidence_files(cases, artifacts, before), [])
                digest = gui_verifier.capture_digest(cases, artifacts)
                self.assertIsNotNone(digest)
                changed.write_text("changed again", encoding="utf-8")
                self.assertNotEqual(digest, gui_verifier.capture_digest(cases, artifacts))
                changed.write_text("current attempt", encoding="utf-8")

    def test_absolute_references_and_containment_are_enforced(self):
        root, reports, artifacts = self._setup_artifacts()
        inside = artifacts / "absolute.log"
        inside.write_text("previous attempt", encoding="utf-8")
        before = gui_verifier._snapshot_gui_artifacts(reports)

        stale = [{
            "id": "abs", "mode": "automated_test", "status": "passed",
            "evidence": [str(inside)],
        }]
        self.assertEqual(gui_verifier._verify_gui_evidence_files(stale, artifacts), [])
        self.assertEqual(
            gui_verifier._verify_fresh_gui_evidence_files(stale, artifacts, before),
            [f"stale_gui_evidence_file:abs:{inside}"],
        )
        inside.write_text("current attempt", encoding="utf-8")
        self.assertEqual(gui_verifier._verify_fresh_gui_evidence_files(stale, artifacts, before), [])

        outside = root / "outside.log"
        outside.write_text("outside", encoding="utf-8")
        sibling = artifacts.parent / "sibling.log"
        sibling.write_text("sibling", encoding="utf-8")
        symlink = artifacts / "escape.log"
        symlink.symlink_to(outside)
        for ref in (str(outside), "../sibling.log", "escape.log"):
            with self.subTest(ref=ref):
                cases = [{
                    "id": "escape", "mode": "automated_test", "status": "passed",
                    "evidence": [ref],
                }]
                errors = gui_verifier._verify_gui_evidence_files(cases, artifacts)
                self.assertTrue(any("outside_gui_evidence_file" in error for error in errors), errors)
                self.assertIsNone(gui_verifier.capture_digest(cases, artifacts))

    def test_stale_mixed_with_fresh_evidence_is_rejected_only_for_stale(self):
        _, reports, artifacts = self._setup_artifacts()
        (artifacts / "stale.log").write_text("previous attempt", encoding="utf-8")
        before = gui_verifier._snapshot_gui_artifacts(reports)
        (artifacts / "fresh.json").write_text('{"current": true}', encoding="utf-8")

        cases = [{
            "id": "mixed", "mode": "automated_test", "status": "passed",
            "evidence": ["fresh.json", "stale.log"],
        }]
        self.assertEqual(gui_verifier._verify_gui_evidence_files(cases, artifacts), [])
        self.assertEqual(
            gui_verifier._verify_fresh_gui_evidence_files(cases, artifacts, before),
            ["stale_gui_evidence_file:mixed:stale.log"],
        )

        ui_stale_log = artifacts / "ui.log"
        ui_stale_log.write_text("previous ui log", encoding="utf-8")
        before_ui = gui_verifier._snapshot_gui_artifacts(reports)
        (artifacts / "ui-shot.png").write_bytes(b"\x89PNG\r\n\x1a\nfresh")
        ui_cases = [{
            "id": "ui-mixed", "mode": "native_interaction", "status": "passed",
            "evidence": ["ui-shot.png", "ui.log"],
        }]
        self.assertEqual(
            gui_verifier._verify_fresh_gui_evidence_files(ui_cases, artifacts, before_ui),
            ["stale_gui_evidence_file:ui-mixed:ui.log"],
        )
        digest = gui_verifier.capture_digest(ui_cases, artifacts)
        self.assertIsNotNone(digest)
        (artifacts / "ui-shot.png").write_bytes(b"\x89PNG\r\n\x1a\nchanged")
        self.assertNotEqual(digest, gui_verifier.capture_digest(ui_cases, artifacts))

    def test_image_requirements_and_non_file_references_are_preserved(self):
        _, reports, artifacts = self._setup_artifacts()
        (artifacts / "old.png").write_bytes(b"\x89PNG\r\n\x1a\nold")
        before = gui_verifier._snapshot_gui_artifacts(reports)
        (artifacts / "fresh.png").write_bytes(b"\x89PNG\r\n\x1a\nfresh")
        (artifacts / "notes.log").write_text("fresh notes", encoding="utf-8")

        non_file = [{
            "id": "url", "mode": "native_interaction", "status": "passed",
            "evidence": ["fixture://screenshot"],
        }]
        self.assertEqual(gui_verifier._verify_gui_evidence_files(non_file, artifacts), [])
        self.assertEqual(gui_verifier._verify_fresh_gui_evidence_files(non_file, artifacts, before), [])
        self.assertIsNone(gui_verifier.capture_digest(non_file, artifacts))

        no_image = [{
            "id": "no-image", "mode": "native_interaction", "status": "passed",
            "evidence": ["notes.log"],
        }]
        self.assertEqual(gui_verifier._verify_gui_evidence_files(no_image, artifacts), [])
        self.assertIsNone(gui_verifier.capture_digest(no_image, artifacts))

        image_case = [{
            "id": "image", "mode": "native_interaction", "status": "passed",
            "evidence": ["fresh.png", "fixture://ignored.png"],
        }]
        self.assertEqual(gui_verifier._verify_gui_evidence_files(image_case, artifacts), [])
        self.assertEqual(gui_verifier._verify_fresh_gui_evidence_files(image_case, artifacts, before), [])
        digest = gui_verifier.capture_digest(image_case, artifacts)
        self.assertIsNotNone(digest)
        (artifacts / "fresh.png").write_bytes(b"\x89PNG\r\n\x1a\nchanged")
        self.assertNotEqual(digest, gui_verifier.capture_digest(image_case, artifacts))

        stale_image = [{
            "id": "stale-image", "mode": "native_interaction", "status": "passed",
            "evidence": ["old.png"],
        }]
        self.assertEqual(
            gui_verifier._verify_fresh_gui_evidence_files(stale_image, artifacts, before),
            ["stale_gui_evidence_file:stale-image:old.png"],
        )

    def test_malformed_missing_empty_and_unreadable_evidence_is_rejected_conservatively(self):
        _, _, artifacts = self._setup_artifacts()
        (artifacts / "good.log").write_text("ok", encoding="utf-8")
        (artifacts / "empty.log").write_text("", encoding="utf-8")
        (artifacts / "dir.log").mkdir()

        malformed = [
            ("nul", [{"id": "nul", "mode": "automated_test", "status": "passed",
                      "evidence": ["bad\x00path"]}]),
            ("not-list", [{"id": "not-list", "mode": "automated_test", "status": "passed",
                           "evidence": "good.log"}]),
            ("non-string", [{"id": "non-string", "mode": "automated_test", "status": "passed",
                             "evidence": [123]}]),
            ("missing", [{"id": "missing", "mode": "automated_test", "status": "passed",
                          "evidence": ["good.log", "missing.log"]}]),
            ("empty", [{"id": "empty", "mode": "automated_test", "status": "passed",
                        "evidence": ["empty.log"]}]),
            ("directory", [{"id": "directory", "mode": "automated_test", "status": "passed",
                            "evidence": ["dir.log"]}]),
        ]
        for name, cases in malformed:
            with self.subTest(name=name):
                errors = gui_verifier._verify_gui_evidence_files(cases, artifacts)
                self.assertTrue(errors, name)
                self.assertIsNone(gui_verifier.capture_digest(cases, artifacts))
                self.assertEqual(gui_verifier._verify_fresh_gui_evidence_files(cases, artifacts, {}), [])

        unreadable = [{
            "id": "unreadable", "mode": "automated_test", "status": "passed",
            "evidence": ["good.log"],
        }]
        with patch.object(Path, "open", side_effect=PermissionError("denied")):
            errors = gui_verifier._verify_gui_evidence_files(unreadable, artifacts)
            self.assertTrue(any("unreadable_gui_evidence_file" in error for error in errors), errors)
        with patch.object(gui_verifier.os, "open", side_effect=PermissionError("denied")):
            self.assertIsNone(gui_verifier.capture_digest(unreadable, artifacts))

    def test_gui_design_fresh_screenshots_only_credit_contained_current_images(self):
        root, reports, artifacts = self._setup_artifacts()
        old = artifacts / "old.png"
        old.write_bytes(b"\x89PNG\r\n\x1a\nold")
        before = gui_verifier._snapshot_gui_artifacts(reports)

        fresh = artifacts / "fresh.png"
        fresh.write_bytes(b"\x89PNG\r\n\x1a\ncurrent")
        outside = root / "outside.png"
        outside.write_bytes(b"\x89PNG\r\n\x1a\noutside-current")
        (artifacts / "escape.png").symlink_to(outside)
        (reports / "sibling").mkdir()
        (reports / "sibling" / "other.png").write_bytes(b"\x89PNG\r\n\x1a\nsibling-current")

        self.assertEqual(
            gui_design_verifier._fresh_gui_screenshots(reports, before),
            [str(fresh.resolve())],
        )

    def test_unchanged_legitimate_metadata_does_not_affect_freshness_or_digest(self):
        _, reports, artifacts = self._setup_artifacts()
        before = gui_verifier._snapshot_gui_artifacts(reports)
        (artifacts / "current.log").write_text("current", encoding="utf-8")
        first = [{
            "id": "meta", "mode": "code_review", "status": "passed",
            "assignment_ref": "same-assignment", "result_ref": "same-result",
            "observed_at": "2026-12-20T00:00:00+09:00", "observed": "same observation",
            "evidence": ["current.log"],
        }]
        second = [dict(first[0], observed="different current observation",
                       assignment_ref="new-assignment")]
        first_digest = gui_verifier.capture_digest(first, artifacts)
        self.assertIsNotNone(first_digest)
        self.assertEqual(first_digest, gui_verifier.capture_digest(second, artifacts))
        self.assertEqual(gui_verifier._verify_gui_evidence_files(first, artifacts), [])
        self.assertEqual(gui_verifier._verify_gui_evidence_files(second, artifacts), [])
        self.assertEqual(gui_verifier._verify_fresh_gui_evidence_files(first, artifacts, before), [])
        self.assertEqual(gui_verifier._verify_fresh_gui_evidence_files(second, artifacts, before), [])

    def test_gui_design_reused_relative_screenshots_are_role_bound_and_contained(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        reports = root / "reports"
        background = reports / "gui-artifacts" / "gui-background"
        live = reports / "gui-artifacts" / "gui-live"
        background.mkdir(parents=True)
        live.mkdir(parents=True)
        bg_shot = background / "c-home.png"
        bg_shot.write_bytes(b"\x89PNG\r\n\x1a\nbackground-current")
        live_shot = live / "l-home.png"
        live_shot.write_bytes(b"\x89PNG\r\n\x1a\nlive-current")
        reports_root_shot = reports / "root.png"
        reports_root_shot.write_bytes(b"\x89PNG\r\n\x1a\nroot")
        artifacts_root_shot = reports / "gui-artifacts" / "top.png"
        artifacts_root_shot.write_bytes(b"\x89PNG\r\n\x1a\ntop")
        outside = root / "outside.png"
        outside.write_bytes(b"\x89PNG\r\n\x1a\noutside")
        (background / "escape.png").symlink_to(outside)
        (background / "loop.png").symlink_to("loop.png")

        background_results = reports / "gui-background-results.json"
        background_results.write_text(json.dumps({"cases": [{
            "id": "c-home", "status": "passed",
            "evidence": ["c-home.png", "root.png", "top.png",
                         "../gui-live/l-home.png", "escape.png", "loop.png",
                         str(outside)],
        }]}), encoding="utf-8")
        live_results = reports / "gui-live-results.json"
        live_results.write_text(json.dumps({"cases": [{
            "id": "c-live", "status": "passed",
            "evidence": ["l-home.png", "c-home.png", "../gui-background/c-home.png"],
        }]}), encoding="utf-8")
        background_verdict = {
            "role": "gui-background", "verdict": "pass", "findings": [],
            "checked_sha": "a" * 40, "evidence": ["c-home.png"],
            "unverified_items": [], "next_action": None,
        }
        live_verdict = {
            "role": "gui-live", "verdict": "pass", "findings": [],
            "checked_sha": "a" * 40, "evidence": [str(live_results)],
            "unverified_items": [], "next_action": None,
        }
        ctx = {
            "verification_results": {
                "gui-background": background_verdict,
                "gui-live": live_verdict,
            },
            "gui_passed_cases": {
                "c-home": {
                    "id": "c-home", "status": "passed",
                    "evidence": [
                        "c-home.png", "root.png", "top.png", "escape.png", "loop.png",
                        str(outside), str(bg_shot),
                    ],
                },
            },
            "gui_background_results_path": str(background_results),
        }
        reused = gui_design_verifier._current_attempt_reused_screenshots(reports, ctx)
        self.assertEqual(set(reused), {str(bg_shot.resolve()), str(live_shot.resolve())})
        self.assertNotIn(str(reports_root_shot.resolve()), reused)
        self.assertNotIn(str(artifacts_root_shot.resolve()), reused)
        self.assertNotIn(str(outside.resolve()), reused)

        live_only = gui_design_verifier._current_attempt_reused_screenshots(reports, {
            "verification_results": {"gui-live": live_verdict},
            "gui_passed_cases": {},
        })
        self.assertEqual(live_only, [str(live_shot.resolve())])

        failed_background = dict(background_verdict, verdict="fail")
        self.assertEqual(
            gui_design_verifier._current_attempt_reused_screenshots(reports, {
                "verification_results": {"gui-background": failed_background},
                "gui_passed_cases": ctx["gui_passed_cases"],
                "gui_background_results_path": str(background_results),
            }),
            [],
        )
        mismatched_role = dict(live_verdict, role="gui-background")
        self.assertEqual(
            gui_design_verifier._current_attempt_reused_screenshots(reports, {
                "verification_results": {"gui-live": mismatched_role},
                "gui_passed_cases": {},
            }),
            [],
        )


class GuiVerifierRetryFreshnessTest(IsolatedRunnerTestCase):
    MODES = ("automated_test", "code_review", "document_review")

    def _fixture(self, root: Path, *, run_id: str) -> dict:
        repo = root / "repo"
        head = _init_git_repo(repo)
        artifact_id = gui_backends.compute_artifact_id(repo / "app.bin")
        plan = {
            "schema_version": 1,
            "project_id": "gui-proj",
            "plan_id": "acc-plan-1",
            "task_id": "acc-task-1",
            "stage": "bound",
            "revision": head,
            "target_surface": "native",
            "artifact_id": artifact_id,
            "features": [{"id": "f1", "required_modes": list(self.MODES)}],
            "cases": [{
                "id": f"c-{mode}",
                "task_ref": "t1",
                "feature_id": "f1",
                "owner": "omb-runner-gui",
                "role": "reviewer",
                "mode": mode,
                "required": True,
                "preconditions": ["repo ready"],
                "steps": [f"review {mode}"],
                "expected": ["evidence verified"],
            } for mode in self.MODES],
        }
        plan_path = root / "acceptance-bound.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        cfg = cfg_mod.RunnerConfig(
            state_dir=root / "state",
            db_path=root / "state" / "runner.sqlite3",
            agent_desktop_bin=_make_mock_agent_desktop(root),
        )
        rc, out, err = verifiers.integrations.acceptance_check(cfg, str(plan_path))
        self.assertEqual(rc, 0, msg=err or out)
        contracts = (out.get("result") or {}).get("case_contract_sha256") or {}
        self.assertEqual(set(contracts), {f"c-{mode}" for mode in self.MODES})
        run = {
            "run_id": run_id,
            "task_id": "t1",
            "current_sha": head,
            "base_sha": head,
            "repo_root": str(repo),
        }
        ctx = {
            "task_snapshot": {
                "task_id": "t1",
                "title": "GUI review feature",
                "goal": "Verify review evidence",
                "acceptance": ["GUI cases pass"],
            },
            "acceptance_plan_path": str(plan_path),
        }
        reports_dir = cfg.state_dir / "runs" / run_id / "reports"
        artifacts_dir = reports_dir / "gui-artifacts" / "gui-background"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        tier_results_path = reports_dir / "gui-gui-background-acceptance-results.json"
        return {
            "cfg": cfg, "run": run, "ctx": ctx, "plan": plan,
            "contracts": contracts, "reports_dir": reports_dir,
            "artifacts_dir": artifacts_dir, "tier_results_path": tier_results_path,
        }

    def _run_background(self, fixture: dict, fake_run_cli, *, attempt: int = 2) -> dict:
        cand = {
            "id": "agy-neon-high", "executor": "agy", "model": "mock",
            "effort": "high", "quota_group": "mock",
        }
        spec = {
            "role": "gui-background", "strategy": "gui-background",
            "backend": "agent-desktop", "required": True, "resources": [],
            "artifact_path": "app.bin",
        }
        with (
            patch.object(repo_profile, "load_run_profile", return_value={}),
            patch.object(verifiers, "_capture_diff_bundle", return_value={"changed_files": []}),
            patch.object(verifiers, "run_cli", side_effect=fake_run_cli),
        ):
            _, outcome, _ = verifiers._run_gui_verify(
                None, fixture["cfg"], fixture["run"], fixture["ctx"], spec,
                pick_candidate_fn=lambda ctx, spec: cand,
                next_attempt_fn=lambda conn, run_id, step: attempt,
                now_fn=lambda: 1000,
            )
        self.assertEqual(outcome, "done")
        return fixture["ctx"]["verification_results"]["gui-background"]

    def _fake_cli(self, fixture: dict, evidence_by_mode: dict[str, list[str]], create_files=None):
        def fake(req, config):
            run_id = fixture["run"]["run_id"]
            log_path = config.state_dir / "runs" / run_id / "logs" / (
                f"gui-gui-background-attempt-{req.attempt}.audit.jsonl"
            )
            log_path.parent.mkdir(parents=True, exist_ok=True)
            events = [{
                "backend": "agent-desktop", "mode": "background",
                "command": "snapshot", "exit_code": 0,
                "argv": ["snapshot", "--app", "Demo", "-i"],
            }]
            log_path.write_text(
                "".join(json.dumps(event) + "\n" for event in events),
                encoding="utf-8",
            )
            if create_files is not None:
                create_files()
            match = re.search(r"Write your acceptance results JSON to: `([^`]+)`", req.prompt)
            self.assertIsNotNone(match)
            plan = fixture["plan"]
            contracts = fixture["contracts"]
            rows = [{
                "id": case["id"],
                "owner": case["owner"],
                "mode": case["mode"],
                "revision": plan["revision"],
                "artifact_id": plan["artifact_id"],
                "status": "passed",
                "assignment_ref": "assign-current",
                "result_ref": "result-current",
                "observed_at": "2026-12-20T00:00:00+09:00",
                "observed": "current evidence observed",
                "evidence": evidence_by_mode[case["mode"]],
                "contract_sha256": contracts[case["id"]],
            } for case in plan["cases"]]
            results = {
                key: plan[key] for key in (
                    "schema_version", "project_id", "plan_id", "task_id",
                    "revision", "artifact_id",
                )
            }
            results["cases"] = rows
            Path(match.group(1)).write_text(json.dumps(results), encoding="utf-8")
            return SimpleNamespace(
                status="ok",
                exit_code=0,
                session_id="session-retry",
                structured_output={
                    "role": "gui-background",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": plan["revision"],
                    "evidence": [],
                    "unverified_items": [],
                    "next_action": None,
                },
                stdout_log_path=None,
                stderr_log_path=None,
                error_detail=None,
                retry_after_sec=None,
            )

        return fake

    def test_retry_with_stale_relative_and_absolute_references_cannot_pass_or_emit_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self._fixture(Path(directory), run_id="retry-stale")
            artifacts = fixture["artifacts_dir"]
            (artifacts / "result.log").write_text("previous log", encoding="utf-8")
            (artifacts / "result.json").write_text('{"previous": true}', encoding="utf-8")
            (artifacts / "result").write_text("previous extensionless", encoding="utf-8")
            stale_record = b'{"previous_results": true}\n'
            fixture["tier_results_path"].write_bytes(stale_record)

            verdict = self._run_background(
                fixture,
                self._fake_cli(fixture, {
                    "automated_test": ["result.log"],
                    "code_review": [str(artifacts / "result.json")],
                    "document_review": ["result"],
                }),
                attempt=2,
            )
            self.assertNotEqual(verdict["verdict"], "pass", verdict)
            self.assertEqual(verdict["verdict"], "unverified")
            self.assertNotIn("gui_receipt", verdict)
            self.assertTrue(verdict["unverified_items"])
            for name in ("result.log", "result.json", "result"):
                self.assertTrue(
                    any(f"stale_gui_evidence_file:" in finding and name in finding
                        for finding in verdict["findings"]),
                    verdict["findings"],
                )
            archived = fixture["tier_results_path"].with_name(
                "gui-gui-background-acceptance-results.attempt-2.previous.json"
            )
            self.assertEqual(archived.read_bytes(), stale_record)

    def test_retry_with_fresh_local_review_files_passes_with_matching_receipt_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = self._fixture(Path(directory), run_id="retry-fresh")
            artifacts = fixture["artifacts_dir"]
            changed = artifacts / "current.log"
            changed.write_text("previous log", encoding="utf-8")
            (artifacts / "older-attempt.png").write_bytes(b"\x89PNG\r\n\x1a\nolder")
            stale_record = b'{"previous_results": true}\n'
            fixture["tier_results_path"].write_bytes(stale_record)

            def write_current_files():
                changed.write_text("current log", encoding="utf-8")
                (artifacts / "current.json").write_text('{"current": true}', encoding="utf-8")
                (artifacts / "current-result").write_text("current extensionless", encoding="utf-8")

            verdict = self._run_background(
                fixture,
                self._fake_cli(fixture, {
                    "automated_test": ["current.log"],
                    "code_review": [str(artifacts / "current.json")],
                    "document_review": ["current-result"],
                }, create_files=write_current_files),
                attempt=2,
            )
            self.assertEqual(verdict["verdict"], "pass", verdict)
            receipt = verdict.get("gui_receipt")
            self.assertIsInstance(receipt, dict, verdict)
            self.assertEqual(receipt["attempt"], 2)
            self.assertEqual(receipt["artifact_id"], fixture["plan"]["artifact_id"])
            self.assertIsNotNone(receipt["captures_sha256"])
            results_data = json.loads(fixture["tier_results_path"].read_text(encoding="utf-8"))
            self.assertEqual(
                receipt["captures_sha256"],
                gui_verifier.capture_digest(results_data["cases"], artifacts),
            )
            self.assertEqual(
                receipt["results_sha256"],
                hashlib.sha256(fixture["tier_results_path"].read_bytes()).hexdigest(),
            )
            archived = fixture["tier_results_path"].with_name(
                "gui-gui-background-acceptance-results.attempt-2.previous.json"
            )
            self.assertEqual(archived.read_bytes(), stale_record)


if __name__ == "__main__":
    unittest.main()
