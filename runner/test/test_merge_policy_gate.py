from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from omb_runner import cli, state_machine, store, verifiers
from omb_runner.adapters import CliResult
from omb_runner.config import RunnerConfig
from omb_runner.verifiers.merge_findings import enforce_merge_findings


class MergePolicyGateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.state = root / "state"
        self.test_marker = root / "merge-test-executions"
        self.test_command = f"printf x >> {shlex.quote(str(self.test_marker))}"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Test")
        self.git("config", "user.email", "runner@example.test")
        self.base_sha = self.commit(".omb-runner.json", json.dumps(self.profile()))
        self.git("switch", "-q", "-c", "candidate")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, capture_output=True, text=True, check=True,
        ).stdout.strip()

    def commit(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self.git("add", "--", path)
        self.git("commit", "-q", "-m", f"update {path}")
        return self.git("rev-parse", "HEAD")

    def profile(self):
        return {
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "codex-sol",
                "documentation_paths": ["docs/**"],
                "stages": {
                    "slice": {},
                    "pr": {},
                    "merge": {"test_commands": [self.test_command]},
                },
            },
        }

    def runner(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["--state-dir", str(self.state), "--db", str(self.state / "runner.sqlite3"), *args])
        return code, json.loads(output.getvalue())

    def merge_review(self, candidate, *args, base=None):
        return self.runner(
            "review", "--repo", str(self.repo), "--stage", "merge",
            "--base", base or self.base_sha, "--candidate-sha", candidate, *args,
        )

    def test_candidate_cannot_write_its_own_merge_policy(self):
        tampered = self.profile()
        policy = tampered["verification_policy"]
        policy["merge_review_profile"] = "candidate-selected-reviewer"
        policy["stages"]["merge"]["test_commands"] = ["true"]
        candidate = self.commit(".omb-runner.json", json.dumps(tampered))

        code, out = self.merge_review(candidate, "--preview-policy")
        self.assertEqual(code, 0, out)
        plan = out["verification_plan"]
        self.assertEqual(plan["test_commands"], [self.test_command])
        self.assertEqual([spec["profile"] for spec in plan["verification_specs"]], ["codex-sol"])
        self.assertFalse(self.test_marker.exists())

    def test_base_must_be_ancestor_of_exact_clean_candidate(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with self.subTest(condition="different candidate"):
            code, out = self.merge_review(self.base_sha, "--preview-policy")
            self.assertEqual(code, 2, out)
        with self.subTest(condition="dirty candidate"):
            (self.repo / "docs" / "README.md").write_text("# Dirty", encoding="utf-8")
            code, out = self.merge_review(candidate, "--preview-policy")
            self.assertEqual(code, 2, out)
            self.git("restore", "docs/README.md")
        with self.subTest(condition="advanced base"):
            self.git("switch", "-q", "main")
            advanced_base = self.commit("other.py", "value = 42")
            self.git("switch", "-q", "candidate")
            code, out = self.merge_review(candidate, "--preview-policy", base=advanced_base)
            self.assertEqual(code, 2, out)

    def test_exact_merge_evidence_is_reused_without_running_tests_again(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            first_code, first = self.merge_review(candidate)
            second_code, second = self.merge_review(candidate)

        self.assertEqual(first_code, 0, first)
        self.assertEqual(second_code, 0, second)
        self.assertEqual(first["state"], "DONE")
        self.assertEqual(second["run_id"], first["run_id"])
        self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "x")
        self.assertEqual(first["merge_candidate"]["base_sha"], self.base_sha)
        self.assertEqual(first["merge_candidate"]["candidate_sha"], candidate)
        self.assertRegex(first["merge_candidate"]["policy_sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(second["merge_candidate"], first["merge_candidate"])

    def test_shared_merge_review_links_registered_items_on_reuse(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            for item in ("reader", "undo"):
                store.register_work_item(conn, work_item_id=item, project_id="studio",
                                         title=item, acceptance=["Review passes"])
            first_code, first = self.merge_review(candidate, "--work-item-id", "reader")
            second_code, second = self.merge_review(candidate, "--work-item-id", "undo")
            self.assertEqual(first_code, 0, first)
            self.assertEqual(second_code, 0, second)
            self.assertEqual(first["run_id"], second["run_id"])
            self.assertEqual(self.merge_review(candidate, "--work-item-id", "unknown")[0], 2)
            rows = conn.execute("SELECT work_item_id, run_id FROM work_item_runs ORDER BY work_item_id")
            self.assertEqual([tuple(r) for r in rows], [("reader", first["run_id"]), ("undo", first["run_id"])])
            self.assertEqual(self.test_marker.read_text(), "x")

    def test_duplicate_merge_while_initial_run_active_returns_non_success(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with patch.object(
            state_machine, "drive",
            side_effect=lambda conn, config, run_id, **kwargs: state_machine.build_summary(conn, run_id),
        ) as drive:
            _, first = self.merge_review(candidate)
            code, duplicate = self.merge_review(candidate)

        self.assertNotEqual(duplicate["state"], "DONE")
        self.assertNotEqual(code, 0, duplicate)
        self.assertEqual(first["run_id"], duplicate["run_id"])
        drive.assert_called_once()
        self.assertFalse(self.test_marker.exists())

    def test_pr_done_does_not_satisfy_same_candidate_merge_requirements(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            pr_code, pr = self.runner(
                "review", "--repo", str(self.repo), "--stage", "pr", "--base", self.base_sha,
            )
            self.assertFalse(self.test_marker.exists())
            merge_code, merge = self.merge_review(candidate)

        self.assertEqual(pr_code, 0, pr)
        self.assertEqual(pr["state"], "DONE")
        self.assertEqual(merge_code, 0, merge)
        self.assertNotEqual(merge["run_id"], pr["run_id"])
        self.assertEqual(merge["merge_candidate"]["candidate_sha"], candidate)
        self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "x")

    def test_failed_base_policy_test_does_not_start_deep_review(self):
        self.git("switch", "-q", "main")
        policy = self.profile()
        policy["verification_policy"]["stages"]["merge"]["test_commands"] = ["exit 7"]
        base = self.commit(".omb-runner.json", json.dumps(policy))
        self.git("switch", "-q", "-C", "candidate")
        candidate = self.commit("src/changed.py", "value = 1")

        with patch.object(verifiers, "run_cli", side_effect=AssertionError("test failure should block the reviewer")):
            code, out = self.merge_review(candidate, base=base)
        self.assertEqual(code, 1, out)
        self.assertEqual(out["state"], "BLOCKED")
        self.assertEqual(out["merge_candidate"]["candidate_sha"], candidate)

    def test_different_trusted_base_gets_distinct_evidence_for_same_candidate(self):
        self.git("switch", "-q", "main")
        newer_base = self.commit("docs/notes.md", "# Main advanced")
        self.git("switch", "-q", "-C", "candidate")
        candidate = self.commit("docs/README.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            first_code, first = self.merge_review(candidate)
            second_code, second = self.merge_review(candidate, base=newer_base)

        self.assertEqual(first_code, 0, first)
        self.assertEqual(second_code, 0, second)
        self.assertNotEqual(second["run_id"], first["run_id"])
        self.assertEqual(second["merge_candidate"]["base_sha"], newer_base)
        self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "xx")

    def run_deep_review(self, candidate, response=None, *, check_reuse=True):
        self.test_marker.unlink(missing_ok=True)
        catalog = self.state.parent / "catalog.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol",
            "executor": "codex",
            "model": "test-premium-model",
            "effort": "high",
            "environment": "local",
            "quota_group": "test-premium",
            "availability": "available",
        }]}), encoding="utf-8")

        def fake_cli(request, config):
            self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "x")
            self.assertEqual(request.model, "test-premium-model")
            self.assertIn("동일 기준·후보 SHA에서 runner가 직접 통과시킨 검사", request.prompt)
            self.assertIn(self.test_command, request.prompt)
            self.assertIn("policy-preflight-1-0.log", request.prompt)
            self.assertIn("기존 호출자·의존성", request.prompt)
            self.assertIn("finder1.2" if request.step_name.endswith(":synth") else "기존 문제", request.prompt)
            self.assertIn("필수 검증 누락만 unverified_items", request.prompt)
            self.assertNotIn("unverified_items에 참고 사항", request.prompt)
            self.assertNotIn("반드시 unverified_items에만", request.prompt)
            return CliResult(
                status="ok",
                exit_code=0,
                session_id=None,
                stdout_log_path=None,
                stderr_log_path=None,
                error_detail=None,
                retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": candidate,
                    "evidence": ["reviewed candidate"],
                    "unverified_items": [],
                    "next_action": None,
                    **(response(request.step_name.split(":")[-1]) if response else {}),
                },
            )

        # The fixture catalog must not inherit this machine's provider cooldowns.
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "readiness.json")}), patch.object(
            verifiers, "run_cli", side_effect=fake_cli,
        ) as verifier:
            first_code, first = self.merge_review(candidate, "--catalog", str(catalog))
            if check_reuse:
                second_code, second = self.merge_review(candidate, "--catalog", str(catalog))
                self.assertEqual(first_code, second_code)
                self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["verification_results"]["code-reviewer"]["review_base_sha"], self.base_sha)
        self.assertCountEqual(
            [args[0].step_name.rsplit(":", 1)[-1] for args, _ in verifier.call_args_list],
            ["finder1", "finder2", "synth"],
        )
        return first_code, first

    def test_passing_code_candidate_runs_one_deep_review_set(self):
        code, result = self.run_deep_review(self.commit("src/changed.py", "value = 1"))
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")

    def test_resumed_gate_rejects_stale_identity_and_review(self):
        original = state_machine.HANDLERS["GATING"]
        for stale in ("identity", "result", "skipped"):
            def resumed(conn, config, run, now_fn):
                ctx = run["context"]
                review = ctx["verification_results"]["code-reviewer"]
                if stale == "identity":
                    ctx["merge_candidate"].pop("merge_findings_version", None)
                elif stale == "result":
                    review["merge_findings_version"] = 1
                else:
                    review["synthesizer_skipped"] = True
                return original(conn, config, run, now_fn)

            with self.subTest(stale=stale), patch.dict(state_machine.HANDLERS, GATING=resumed):
                code, result = self.run_deep_review(self.commit("src/changed.py", stale), check_reuse=False)
                self.assertEqual(code, 1, result)
                self.assertIn("stale_merge_review", str(result["gate_summary"]["failures"]))

    def test_failed_review_keeps_confirmed_follow_up_in_report(self):
        candidate = self.commit("src/changed.py", "value = 1")
        item = ("FOLLOW_UP: .omb-runner.json:1 | duplicated critical-path terminology | "
                "both labels already exist on main | changed module reads neither label | "
                "align descriptions in a later edit")
        confirmation = "FOLLOW_UP: finder1.1 | reviewed the separate parser and its consumers"

        def response(step):
            if step == "finder1":
                return {"findings": [item]}
            if step == "synth":
                return {"verdict": "fail", "findings": [confirmation, "BLOCKER: broken caller"]}
            return {}

        code, result = self.run_deep_review(candidate, response)
        self.assertEqual(code, 1)
        review = result["verification_results"]["code-reviewer"]
        self.assertEqual(review["verdict"], "fail")
        self.assertIn("BLOCKER: broken caller", review["findings"])
        self.assertEqual(review["follow_ups"]["finder1.1"]["finding"], item)
        self.assertIn(item, Path(review["evidence"][-1]).read_text())

    def test_follow_up_requires_unchanged_source_and_independent_confirmation(self):
        self.commit("old.py", "def unused(): pass\n")
        (self.repo / "link.py").symlink_to("old.py")
        self.git("add", "link.py")
        base = self.commit("modified.py", "def other(): pass\n")
        self.commit("new.py", "def added(): pass\n")
        head = self.commit("modified.py", "def other(): pass\nchanged = True\n")
        evidence = (" | unused helper is duplicated | base has two legacy formatters"
                    " | new entry point imports only the parser | consolidate the old formatters")
        confirmation = "FOLLOW_UP: finder1.2 | checked the parser imports and its transitive dependencies"
        report = dict(verdict="pass", checked_sha=head, evidence=["checked callers"], unverified_items=[], findings=[])

        def review(location="old.py:1", confirmations=(confirmation,), note=evidence, **override):
            first = dict(report, findings=["NIT: spelling", "FOLLOW_UP: " + location + note])
            first.update(override)
            synth = dict(report, findings=list(confirmations))
            enforce_merge_findings(self.repo, base, head, {"finder1": first, "finder2": report}, synth)
            return synth

        out = review()
        self.assertEqual(out["verdict"], "pass", out)
        record = out["follow_ups"]["finder1.2"]
        self.assertEqual((record["base_sha"], record["candidate_sha"]), (base, head))
        self.assertIn("consolidate", record["finding"])
        self.assertEqual(review(note=evidence.replace("helper", "critical-path helper"))["verdict"], "pass")
        self.assertEqual(review(note=evidence.replace("helper", "helper BLOCKER: bug"))["verdict"], "fail")
        mixed = review(confirmations=[confirmation, "SHOULD_FIX: another problem"])
        self.assertEqual(mixed["verdict"], "fail")
        self.assertEqual(mixed["follow_ups"], out["follow_ups"])
        for loc in ("modified.py:1", "new.py:1", "missing:1", "link.py:1", "old.py:2", "../old.py:1", "old.py:0"):
            with self.subTest(loc=loc):
                self.assertEqual(review(loc)["verdict"], "fail")
        for change in (dict(confirmations=[]), dict(confirmations=[confirmation]*2), dict(note=" | incomplete"),
                       dict(confirmations=[confirmation.replace("finder1.2", "finder2.2")]),
                       dict(confirmations=["FOLLOW_UP: finder1.2 | new entry point imports only the parser"]),
                       dict(checked_sha=base), dict(unverified_items=["caller"]), dict(evidence=[]), dict(evidence=["."]),
                       dict(verdict="unverified"), dict(verdict="fail")):
            with self.subTest(change=change):
                self.assertEqual(review(**change)["verdict"], "fail")

    def test_no_silent_downgrade_or_promotion_of_failed_review(self):
        report = dict(verdict="pass", checked_sha=self.base_sha, findings=[], evidence=["checked callers"],
                      unverified_items=[])
        for item in ("BLOCKER: auth", "SHOULD_FIX: shared parser", "NIT: x\nSHOULD_FIX: y",
                       "NIT: BLOCKER: cost", "NIT: BLOCKER cost", "NIT: nested [SHOULD_FIX] cost",
                       "unknown", "FOLLOW_UP: no proof"):
            for role in ("finder1", "finder2", "synth"):
                with self.subTest(role=role, item=item):
                    reports = {key: dict(report) for key in ("finder1", "finder2", "synth")}
                    reports[role]["findings"] = [item]
                    enforce_merge_findings(self.repo, self.base_sha, self.base_sha, reports, reports["synth"])
                    self.assertEqual(reports["synth"]["verdict"], "fail")
        fail = dict(report, verdict="fail")
        enforce_merge_findings(self.repo, self.base_sha, self.base_sha, {}, fail)
        self.assertEqual(fail["verdict"], "fail")
        self.assertEqual(
            fail["findings"],
            ["BLOCKER: finder1: missing or stale review", "BLOCKER: finder2: missing or stale review"],
        )

    def test_failed_synth_preserves_distinct_finder_blockers_deduplicated(self):
        self.commit("old.py", "def unused(): pass\n")
        base = self.commit("src/app.py", "value = 1\n")
        candidate = self.commit("src/app.py", "value = 2\n")
        unconfirmed = (
            "FOLLOW_UP: old.py:1 | unused helper is duplicated | base already has old helper"
            " | changed file never imports old helper | remove legacy helper later"
        )
        shared_sf = "SHOULD_FIX [race]: worker overwrites shared artifact"
        f2_blocker = "BLOCKER [auth]: missing scope check"

        def response(step):
            if step == "finder1":
                return {"verdict": "fail", "findings": ["BLOCKER: primary bug", shared_sf]}
            if step == "finder2":
                return {"verdict": "fail", "findings": [shared_sf, f2_blocker, unconfirmed]}
            if step == "synth":
                return {"verdict": "fail", "findings": ["BLOCKER: primary bug"]}
            return {}

        self.base_sha = base
        code, result = self.run_deep_review(candidate, response, check_reuse=False)
        self.assertEqual(code, 1, result)
        review_findings = result["verification_results"]["code-reviewer"]["findings"]
        gate_findings = result["gate_summary"]["failures"][0]["findings"]
        self.assertEqual(review_findings, gate_findings)
        self.assertEqual(review_findings.count("BLOCKER: primary bug"), 1)
        self.assertEqual(review_findings.count(shared_sf), 1)
        self.assertIn(f2_blocker, review_findings)
        self.assertTrue(any("finder2.3: missing independent confirmation:" in item for item in review_findings))

        report = dict(verdict="pass", checked_sha=candidate, evidence=["checked callers"], unverified_items=[], findings=[])
        f1 = dict(report, verdict="fail", findings=["BLOCKER: primary bug"])
        synth_same = dict(report, verdict="fail", findings=["BLOCKER: primary bug"])
        enforce_merge_findings(self.repo, base, candidate, {"finder1": f1, "finder2": report}, synth_same)
        self.assertEqual(synth_same["findings"], ["BLOCKER: primary bug"])

        f1_unverified = dict(report, verdict="fail", findings=["BLOCKER: primary bug"], unverified_items=["security"])
        synth_unverified = dict(report, verdict="fail", findings=["BLOCKER: primary bug"])
        enforce_merge_findings(self.repo, base, candidate, {"finder1": f1_unverified, "finder2": report}, synth_unverified)
        self.assertIn("BLOCKER: finder1: incomplete or unsuccessful review", synth_unverified["findings"])

    def test_merge_diff_path_isolated_from_non_merge_diff_bundle(self):
        candidate = self.commit("src/changed.py", "value = 1\n")
        run = {
            "repo_root": str(self.repo),
            "base_sha": self.base_sha,
            "current_sha": candidate,
            "context": {"task_snapshot": {"write_paths": []}},
        }
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        merge_bundle = verifiers._capture_diff_bundle(
            config, run, {"use_jscpd": False}, self.state, diff_base_sha=self.base_sha, merge=True,
        )
        merge_patch_before = merge_bundle["diff_path"].read_bytes()
        (self.repo / "src" / "changed.py").write_text("value = 999  # dirty working tree\n", encoding="utf-8")
        (self.repo / "untracked.py").write_text("extra = True\n", encoding="utf-8")
        working_bundle = verifiers._capture_diff_bundle(
            config, run, {"use_jscpd": False}, self.state, diff_base_sha=self.base_sha, merge=False,
        )
        self.assertNotEqual(merge_bundle["diff_path"], working_bundle["diff_path"])
        self.assertEqual(working_bundle["diff_path"].name, "code-review-diff.patch")
        self.assertTrue(merge_bundle["diff_path"].name.startswith("merge-review-diff-"))
        self.assertEqual(merge_bundle["diff_path"].read_bytes(), merge_patch_before)
        self.assertNotIn(b"999", merge_bundle["diff_path"].read_bytes())
        self.assertIn("999", working_bundle["diff_path"].read_text(encoding="utf-8"))

    def test_ignore_all_submodule_is_included_in_merge_policy_and_diff(self):
        sub_origin = self.state.parent / "sub-origin"
        sub_origin.mkdir()
        def sub_git(*args):
            return subprocess.run(
                ["git", *args], cwd=sub_origin, capture_output=True, text=True, check=True,
            ).stdout.strip()
        sub_git("init", "-q", "-b", "main")
        sub_git("config", "user.name", "Runner Test")
        sub_git("config", "user.email", "runner@example.test")
        (sub_origin / "lib.py").write_text("v = 1\n", encoding="utf-8")
        sub_git("add", "lib.py")
        sub_git("commit", "-q", "-m", "v1")

        self.git("switch", "-q", "main")
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "sub")
        self.git("config", "-f", ".gitmodules", "submodule.sub.ignore", "all")
        self.git("add", ".gitmodules", "sub")
        self.git("commit", "-q", "-m", "add ignored submodule")
        self.base_sha = self.git("rev-parse", "HEAD")

        self.git("switch", "-q", "-C", "candidate")
        (sub_origin / "lib.py").write_text("v = 2\n", encoding="utf-8")
        sub_git("add", "lib.py")
        sub_git("commit", "-q", "-m", "v2")
        subprocess.run(
            ["git", "-c", "protocol.file.allow=always", "pull", "-q", "--ff-only"],
            cwd=self.repo / "sub", capture_output=True, text=True, check=True,
        )
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs" / "README.md").write_text("# Doc + submodule\n", encoding="utf-8")
        self.git("add", "-f", "sub", "docs/README.md")
        self.git("commit", "-q", "-m", "bump submodule and docs")
        candidate = self.git("rev-parse", "HEAD")

        code, preview = self.merge_review(candidate, "--preview-policy")
        self.assertEqual(code, 0, preview)
        plan = preview["verification_plan"]
        self.assertEqual(plan["changed_paths"], ["docs/README.md", "sub"])
        self.assertNotIn("documentation_only", plan["reasons"])
        self.assertIn("merge_deep_review_required", plan["reasons"])
        self.assertEqual([s["role"] for s in plan["verification_specs"]], ["code-reviewer"])

        review_code, result = self.run_deep_review(candidate, check_reuse=False)
        self.assertEqual(review_code, 0, result)
        self.assertEqual(result["state"], "DONE")
        self.assertEqual(result["verification_plan"]["changed_paths"], ["docs/README.md", "sub"])
        self.assertEqual(result["verification_results"]["code-reviewer"]["changed_files_count"], 2)

    def test_optional_jscpd_timeout_does_not_block_merge_review(self):
        candidate = self.commit("src/changed.py", "value = 1\n")
        fake_jscpd = self.state.parent / "fake-jscpd"
        fake_jscpd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_jscpd.chmod(0o700)
        real_run = subprocess.run
        jscpd_calls = 0

        def run_with_jscpd_timeout(args, *a, **kw):
            nonlocal jscpd_calls
            if isinstance(args, list) and args and args[0] == str(fake_jscpd):
                jscpd_calls += 1
                raise subprocess.TimeoutExpired(args, 30)
            return real_run(args, *a, **kw)

        with patch.dict(os.environ, {"OMB_JSCPD_BIN": str(fake_jscpd)}), patch.object(
            subprocess, "run", side_effect=run_with_jscpd_timeout,
        ):
            code, result = self.run_deep_review(candidate, check_reuse=False)
        self.assertGreaterEqual(jscpd_calls, 1)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")
        review = result["verification_results"]["code-reviewer"]
        self.assertIn("optional jscpd skipped (TimeoutExpired)", review["evidence"])
        self.assertIn("jscpd_note=optional jscpd skipped (TimeoutExpired)", Path(review["evidence"][-1]).read_text())

    def test_truncated_merge_diff_stops_before_finders(self):
        candidate = self.commit("src/changed.py", "value = 1")
        with patch.object(verifiers, "MAX_FULL_DIFF_BYTES", 10), patch.object(
            verifiers, "run_cli", side_effect=AssertionError("no model for truncated diff"),
        ):
            code, result = self.merge_review(candidate)
        self.assertEqual(code, 1, result)
        self.assertIn("merge_review_full_diff_truncated", str(result))

    def test_merge_diff_failure_and_incomplete_output_stop_before_finders(self):
        real_run = subprocess.run
        self.commit("src/first.py", "first = 1")
        for kind in ("--stat", "--name-only", "exit", "empty", "partial", "timeout"):
            candidate = self.commit("src/second.py", kind)
            def git(args, *a, **kw):
                if (isinstance(args, list) and "--no-ext-diff" in args
                        and "diff" in args and self.base_sha in args):
                    command = next((flag for flag in ("--stat", "--name-only") if flag in args), "patch")
                    if command == kind or (command == "patch" and not kind.startswith("--")):
                        if kind == "timeout":
                            raise subprocess.TimeoutExpired(args, 30)
                        output = "diff --git a/src/first.py b/src/first.py\n" if kind == "partial" else ""
                        if not kw.get("text"):
                            output = output.encode()
                        return subprocess.CompletedProcess(args, 0 if kind in ("empty", "partial") else 128, output)
                return real_run(args, *a, **kw)
            with self.subTest(kind=kind), patch.object(subprocess, "run", side_effect=git), patch.object(
                verifiers, "run_cli", side_effect=AssertionError("incomplete review must not call a model"),
            ):
                code, result = self.merge_review(candidate)
                self.assertEqual(code, 1, result)
                self.assertIn("merge_review_diff_incomplete", str(result))

    def test_truncated_merge_handles_null_results(self):
        candidate = self.commit("src/changed.py", "value = 1")
        ctx = {"merge_candidate": {"base_sha": self.base_sha, "candidate_sha": candidate},
               "task_snapshot": {"write_paths": []}, "verification_results": None,
               "verification_plan": {"changed_paths": ["src/changed.py"]}}
        run = {"repo_root": str(self.repo), "run_id": "test", "task_id": "review",
               "current_sha": candidate, "base_sha": self.base_sha, "context": ctx}
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        with patch.object(verifiers, "MAX_FULL_DIFF_BYTES", 10):
            verifiers._run_code_review_deep(None, config, run, ctx, {"role": "code-reviewer"},
                                            pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
        self.assertEqual(ctx["verification_results"]["code-reviewer"]["verdict"], "unverified")

    def test_merge_diff_handles_type_change_and_rename(self):
        (self.repo / "link").symlink_to("original")
        self.git("add", "link")
        base = self.commit("original", "hello\n")
        (self.repo / "link").unlink()
        self.git("mv", "original", "renamed")
        candidate = self.commit("link", "plain text\n")
        run = {"repo_root": str(self.repo), "base_sha": base, "current_sha": candidate}
        bundle = verifiers._capture_diff_bundle(None, run, {}, self.state, merge=True)
        self.assertEqual(bundle["changed_files"], ["link", "original", "renamed"])
        self.assertIn("deleted file mode 120000", bundle["inline_excerpt"])
        self.assertIn("+plain text", bundle["inline_excerpt"])

    def test_merge_limit_counts_utf8_bytes(self):
        candidate = self.commit("src/changed.py", "한글" * 128)
        run = {"repo_root": str(self.repo), "base_sha": self.base_sha, "current_sha": candidate}
        bundle = verifiers._capture_diff_bundle(None, run, {}, self.state, merge=True)
        with patch.object(verifiers, "MAX_FULL_DIFF_BYTES", bundle["total_chars"]):
            limited = verifiers._capture_diff_bundle(None, run, {}, self.state, merge=True)
        self.assertTrue(limited["file_truncated"])

    def test_candidate_mutation_by_a_passing_test_blocks_before_model(self):
        self.git("switch", "-q", "main")
        profile = self.profile()
        profile["verification_policy"]["stages"]["merge"]["test_commands"] = [
            "echo 'mutated = True' >> src/changed.py",
        ]
        base = self.commit(".omb-runner.json", json.dumps(profile))
        self.git("switch", "-q", "-C", "candidate")
        candidate = self.commit("src/changed.py", "value = 1")

        with patch.object(verifiers, "run_cli", side_effect=AssertionError("mutated candidate must block")):
            code, out = self.merge_review(candidate, base=base)
        self.assertEqual(code, 1, out)
        self.assertEqual(out["state"], "BLOCKED")
        self.assertIn("policy_candidate_changed", [item.get("reason") for item in out["gate_summary"]["failures"]])

    def test_later_candidate_gets_distinct_evidence(self):
        first_candidate = self.commit("docs/README.md", "# First")
        second_candidate = self.commit("docs/README.md", "# Second")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            self.git("switch", "-q", "--detach", first_candidate)
            first_code, first = self.merge_review(first_candidate)
            self.git("switch", "-q", "--detach", second_candidate)
            second_code, second = self.merge_review(second_candidate)

        self.assertEqual(first_code, 0, first)
        self.assertEqual(second_code, 0, second)
        self.assertNotEqual(second["run_id"], first["run_id"])
        self.assertEqual(second["merge_candidate"]["candidate_sha"], second_candidate)
        self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "xx")


if __name__ == "__main__":
    unittest.main()
