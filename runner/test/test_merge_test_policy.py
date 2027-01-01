"""No Docker daemon, credentials, model or external repository required."""
from copy import deepcopy
import json
import shlex
import sqlite3
from pathlib import Path
from unittest.mock import patch

from omb_runner import deliver, integrations, merge_tests, verifiers
from omb_runner.config import RunnerConfig
from omb_runner.preflight import review_evidence_lines
from omb_runner.verification_policy import build_plan
from omb_runner.verifiers.merge_findings import enforce_merge_findings
from runner_test_case import IsolatedRunnerTestCase
import test_merge_policy_gate as fixtures


ROOT = Path(__file__).resolve().parents[2]
IMAGE = "python@sha256:" + "d" * 64
COMMAND = f"docker run --label omb-runner.unittest=examples {IMAGE} python -m unittest -v"
OK = "test_files (feature.Adapter.test_files) ... ok\n\nRan 1 test in 0.1s\n\nOK\n"


class MergeTests(IsolatedRunnerTestCase):
    def test_scoped_policy_adds_only_relevant_suites(self):
        policy = json.loads((ROOT / ".omb-runner.json").read_bytes())["verification_policy"]
        for path in ("runner/src/omb_runner/experiments/cli.py", "runner/test/fixtures/experiments/data.json",
                     "runner/experiments/registry.json", "runner/bin/experiment-manager",
                     "runner/test/test_experiment_registry.py"):
            scoped = build_plan(policy, stage="merge", changed_paths=[path])
            self.assertEqual(scoped["matched_rules"], ["experiment unit tests"], path)
        for paths in (None, ["runner/src/omb_runner/experiments/adapters.py"],
                      ["runner/src/omb_runner/experiments/assessment.py"]):
            plan = build_plan(policy, stage="merge", changed_paths=paths)
            self.assertEqual(plan["matched_rules"], ["experiment unit tests", "assessment behavior"])
            commands = plan["test_commands"]
            self.assertIn("test_experiment*.py", commands[-2])
            self.assertIn("${OMB_DIFF_BASE}:runner/scripts/assessment_unittest.py", commands[-1])
            for command in commands[-2:]:
                for flag in ("--network none", "--read-only", "--tmpfs /tmp:rw", "dst=/candidate,readonly",
                             "--pull never", "python@sha256:", "--label omb-runner.unittest="):
                    self.assertIn(flag, command)
        other = build_plan(policy, stage="merge", changed_paths=["runner/README.md"])
        self.assertEqual(other["matched_rules"], [])
        self.assertEqual(len(other["test_commands"]), 1)

    def setUp(self):
        self.hub = fixtures.MergePolicyGateTest()
        self.addCleanup(self.hub.doCleanups)
        self.hub.setUp()
        self.log = self.hub.state.parent / "suite.log"
        self.config = RunnerConfig.from_env(state_dir=self.hub.state)
        self.base = self.hub.base_sha
        self.candidate = self.hub.commit("src/changed.py", "value = 2")
        self.run = dict(repo_root=str(self.hub.repo), base_sha=self.base, current_sha=self.candidate)
        self.ctx = dict(merge_candidate=dict(base_sha=self.base, candidate_sha=self.candidate,
                                             policy_sha256="1"*64),
                        verification_plan=dict(stage="merge", test_commands=[COMMAND]))
        self.proof = dict(base_sha=self.base, candidate_sha=self.candidate, dirty=False, failures=[])
        self.ctx["verification_preflight"] = self.proof

    def save_log(self, text, code=0):
        self.log.write_text(text, encoding="utf-8")
        record = dict(command=COMMAND, exit_code=code, timed_out=False, log_path=str(self.log))
        if code == 0:
            _, log, _ = integrations.test_log_unittest(self.config, str(self.log), 0)
            record["test_log"] = log
        self.proof["results"] = [record]

    def test_report_matches_all_revisions_plan_and_log_bytes(self):
        self.save_log(OK)
        report = merge_tests.capture(self.config, self.run, self.ctx, self.proof)
        self.proof["merge_tests"] = report
        self.assertEqual((report["base_sha"], report["head_sha"], report["candidate_sha"]),
                         (self.base, self.candidate, self.candidate))
        suite, = report["suites"]
        self.assertEqual(suite["test_ids"], ["feature.Adapter.test_files"])
        self.assertEqual(suite["image"], IMAGE)
        self.assertEqual(suite["log_sha256"], integrations.sha256_file(self.log))
        self.assertTrue(merge_tests.matches(self.config, self.run, self.ctx))
        prompt = "\n".join(review_evidence_lines(self.proof, self.base, self.candidate))
        for value in (self.base, self.candidate, report["plan_sha256"], suite["log_sha256"],
                      "feature.Adapter.test_files", "unverified_items"):
            self.assertIn(value, prompt)
        for key in ("head_sha", "candidate_sha", "base_sha", "policy_sha256", "plan_sha256", "suites"):
            altered = deepcopy(self.ctx)
            altered["verification_preflight"]["merge_tests"][key] = "stale"
            self.assertFalse(merge_tests.matches(self.config, self.run, altered), key)
        self.log.write_text(OK + "\n")
        self.assertFalse(merge_tests.matches(self.config, self.run, self.ctx))
        self.log.unlink()
        self.assertFalse(merge_tests.matches(self.config, self.run, self.ctx))

    def test_only_complete_assertion_failures_are_confirmed(self):
        failed = ("test_files (feature.Adapter.test_files) ... FAIL\nFAIL: test_files (feature.Adapter.test_files)\n"
                  "Ran 1 test in 0.1s\n\nFAILED (failures=1)\n")
        self.save_log(failed, 1)
        result = merge_tests.capture(self.config, self.run, self.ctx, self.proof)
        self.assertEqual(result["suites"][0]["failures"], 1)
        for code, log in ((1, "startup error"), (1, failed.replace("failures", "errors")),
                          (2, failed), (1, OK), (0, OK.replace("1 test", "3 tests")),
                          (0, OK.replace("OK", "OK (skipped=1)")), (0, OK + OK), (0, "")):
            self.save_log(log, code)
            with self.assertRaises((ValueError, KeyError, TypeError)):
                merge_tests.capture(self.config, self.run, self.ctx, self.proof)
            self.assertFalse(merge_tests.matches(self.config, self.run, self.ctx), (code, log))
        self.save_log(OK)
        self.proof["results"][0]["timed_out"] = True
        self.assertFalse(merge_tests.matches(self.config, self.run, self.ctx))

    def test_exploration_never_hides_missing_coverage(self):
        good = "src/changed.py — verified callers and input boundaries in the changed function"
        note = "EXPLORATORY: src/changed.py — optional extra environment not available"
        clean = dict(verdict="pass", checked_sha=self.candidate, findings=[], evidence=[good], unverified_items=[])
        for evidence, missing in (([good, note], []), ([note], []), ([good, note], ["unknown scope"])):
            result = deepcopy(clean)
            finders = dict(finder1=dict(clean, evidence=evidence, unverified_items=missing), finder2=clean)
            enforce_merge_findings(self.hub.repo, self.base, self.candidate, finders, result,
                                   changed_files=["src/changed.py"])
            self.assertEqual(result["exploratory_limits"], {"finder1": [note]})
            self.assertEqual(result["verdict"], "pass" if good in evidence and not missing else "fail")
            self.assertEqual(bool(result["unverified_items"]), bool(missing or good not in evidence))

    def test_broken_labelled_command_is_incomplete_and_never_sent_to_a_model(self):
        hub = self.hub
        hub.git("switch", "-q", "main")
        policy = hub.profile()
        policy["verification_policy"]["stages"]["merge"]["test_commands"].append(COMMAND)
        hub.base_sha = hub.commit(".omb-runner.json", json.dumps(policy))
        hub.git("switch", "-q", "-c", "broken")
        sha = hub.commit("src/main.py", "value = 1")
        execute = integrations.run_verification_command

        def fixture(command, **kw):
            if command == COMMAND:
                kw["log_path"].write_text("suite did not start")
                return 1, False
            return execute(command, **kw)

        with patch.object(integrations, "run_verification_command", side_effect=fixture), patch.object(
                verifiers, "run_cli", side_effect=AssertionError("incomplete run")):
            code, output = hub.merge_review(sha)
        self.assertEqual((code, output["state"]), (1, "BLOCKED"))
        self.assertIsNone(output["gate_summary"])
        self.assertEqual(output["last_attempt"]["step_name"], "verify:preflight")
        self.assertEqual(output["verification_results"], {})

    def test_review_delivers_manifest_and_rejects_changed_log_on_cache_hit(self):
        hub = self.hub
        hub.git("switch", "-q", "main")
        policy = hub.profile()
        policy["verification_policy"]["stages"]["merge"]["test_commands"].append(COMMAND)
        hub.base_sha = hub.commit(".omb-runner.json", json.dumps(policy))
        hub.git("switch", "-q", "-c", "feature")
        sha = hub.commit("src/main.py", "value = 1")
        execute = integrations.run_verification_command
        observed = []

        def fixture(command, **kw):
            if command == COMMAND:
                observed.append(kw["log_path"])
                kw["log_path"].write_text(OK)
                return 0, False
            return execute(command, **kw)

        with patch.object(integrations, "run_verification_command", side_effect=fixture), patch.object(
                verifiers, "_run_fresh_verifier_cli", wraps=verifiers._run_fresh_verifier_cli) as requests:
            code, output = hub.run_deep_review(sha)
        self.assertEqual(len(requests.call_args_list), 3)
        for call in requests.call_args_list:
            prompt = call.args[4]
            self.assertIn("feature.Adapter.test_files", prompt)
            self.assertIn(integrations.sha256_file(observed[0]), prompt)
        self.assertEqual(code, 0)
        self.assertEqual(len(observed), 1)
        self.assertEqual(output["gate_summary"]["checks"]["merge_tests"]["suites"][0]["tests"], 1)
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("cached result")):
            self.assertEqual(hub.runner("resume", "--run-id", output["run_id"])[0], 0)
            observed[0].write_text(OK.replace("0.1s", "0.2s"))
            for rc, stale in (hub.runner("resume", "--run-id", output["run_id"]),
                              hub.merge_review(sha, "--catalog", str(hub.state.parent / "catalog.json"))):
                self.assertNotEqual(rc, 0)
                self.assertIn("stale_merge_test_evidence", stale["error"])
        observed[0].unlink()
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("stale evidence")):
            rc, rejected = hub.merge_review(sha, "--catalog", str(hub.state.parent / "catalog.json"))
        self.assertNotEqual(rc, 0)
        self.assertIn("stale_merge_test_evidence", rejected["error"])

    def test_verbose_descriptions_reject_partial_duplicate_and_subtest_output(self):
        doc = OK.replace(" ...", "\nCheck two adapter inputs. ...")
        for good in (OK, doc, doc.replace("\n", "\r\n")):
            self.save_log(good)
            report = merge_tests.capture(self.config, self.run, self.ctx, self.proof)
            self.assertEqual(report["suites"][0]["test_ids"], ["feature.Adapter.test_files"])
        for bad in (doc.replace("\nCheck two adapter inputs. ... ok", ""),
                    doc.replace(" ... ok", "\n ... ok"),
                    OK.replace("test_files (", "test_other ("),
                    OK.replace(" ... ok", " ...\n  test_files (feature.Adapter.test_files) (x=1) ... ok"),
                    OK.replace(" ... ok", " ... skipped 'reason'"),
                    OK.replace(" ... ok", " ... ERROR"),
                    (OK.split("\n")[0] + "\n" + OK).replace("1 test", "2 tests"),
                    OK.replace("OK", "OK (skipped=0)")):
            self.save_log(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                merge_tests.capture(self.config, self.run, self.ctx, self.proof)

    def test_unstarted_review_retries_once_in_place_without_overwriting_the_first_run(self):
        hub = self.hub
        hub.git("switch", "-q", "main")
        policy = hub.profile()
        policy["verification_policy"]["stages"]["merge"]["test_commands"].append(COMMAND)
        hub.base_sha = hub.commit(".omb-runner.json", json.dumps(policy))
        hub.git("switch", "-q", "-c", "not-started")
        sha = hub.commit("src/main.py", "value = 1")
        catalog = hub.state.parent / "catalog.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "test-premium-model", "effort": "high",
            "environment": "local", "quota_group": "test-premium", "availability": "available",
        }]}))
        execute = integrations.run_verification_command
        seen = []

        def fixture(command, **kw):
            if command != COMMAND:
                return execute(command, **kw)
            seen.append(kw["log_path"])
            failed = len(seen) == 1
            seen[-1].write_text("suite did not start" if failed else OK)
            return (127 if failed else 0), False

        with patch.object(integrations, "run_verification_command", side_effect=fixture):
            with patch.object(verifiers, "run_cli", side_effect=AssertionError("no verdict")):
                code, original = hub.merge_review(sha, "--catalog", str(catalog))
                self.assertEqual((code, original["state"]), (1, "BLOCKED"), original)
                self.assertIsNone(original.get("gate_summary"))
            code, successor = hub.run_deep_review(sha)
            self.assertEqual(code, 0)
            self.assertNotEqual(original["run_id"], successor["run_id"])
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0], seen[1])
        self.assertEqual(seen[0].read_text(), "suite did not start")
        with sqlite3.connect(hub.state / "runner.sqlite3") as db:
            rows = db.execute("SELECT state, context_json FROM runs ORDER BY rowid").fetchall()
        self.assertEqual([r[0] for r in rows], ["BLOCKED", "DONE"])
        self.assertEqual(json.loads(rows[1][1])["retry_of_incomplete_tests"], original["run_id"])

    def test_assessment_policy_uses_both_objects_without_rewriting_paths(self):
        policy = json.loads((ROOT / ".omb-runner.json").read_bytes())["verification_policy"]
        hub = self.hub
        present = hub.commit("runner/src/omb_runner/experiments/assessment.py", "# assess")
        after = hub.commit("runner/experiments/registry.json", "{}")
        for path in ("runner/bin/experiment-manager", "runner/experiments/registry.json",
                     "runner/src/omb_runner/experiments/cli.py", "runner/src/omb_runner/experiments/registry.py"):
            for left, right, count in ((self.base, self.candidate, 1), (self.candidate, present, 2),
                                       (present, after, 2), (present, self.candidate, 2)):
                plan = build_plan(policy, stage="merge", review_base=left, merge_tree=(hub.repo, right),
                                  changed_paths=[path])
                self.assertEqual(plan["changed_paths"], [path])
                self.assertEqual(len(plan["matched_rules"]), count, (left, right, path))
        with self.assertRaises(ValueError):
            build_plan(policy, stage="merge", review_base="0"*40, merge_tree=(hub.repo, present),
                       changed_paths=["runner/experiments/registry.json"])

    def test_preview_and_final_report_use_the_same_assessment_rules(self):
        hub = self.hub
        policy = hub.profile()
        production = json.loads((ROOT / ".omb-runner.json").read_bytes())["verification_policy"]
        policy["verification_policy"]["stages"]["merge"]["rules"] = production["stages"]["merge"]["rules"]
        hub.git("switch", "-q", "main")
        hub.commit("runner/src/omb_runner/experiments/assessment.py", "# assess")
        hub.base_sha = hub.commit(".omb-runner.json", json.dumps(policy))
        hub.git("switch", "-q", "-c", "edit-cli")
        sha = hub.commit("runner/bin/experiment-manager", "# edited")
        code, before = hub.merge_review(sha, "--preview-policy")
        self.assertEqual(code, 0, before)
        preview = before["verification_plan"]
        self.assertEqual(preview["matched_rules"], ["experiment unit tests", "assessment behavior"])
        self.assertEqual(preview["changed_paths"], ["runner/bin/experiment-manager"])
        execute = integrations.run_verification_command

        def fixture(command, **kw):
            if "--label omb-runner.unittest=" in command:
                kw["log_path"].write_text(OK)
                return 0, False
            return execute(command, **kw)

        with patch.object(integrations, "run_verification_command", side_effect=fixture):
            code, output = hub.run_deep_review(sha)
        self.assertEqual(code, 0, output)
        self.assertEqual(output["verification_plan"], preview)
        suites = output["gate_summary"]["checks"]["merge_tests"]["suites"]
        self.assertEqual([s["suite"] for s in suites], ["experiments", "assessment"])

    def test_scoped_delivery_executes_only_fixed_isolated_docker_commands(self):
        policy = json.loads((ROOT / ".omb-runner.json").read_bytes())["verification_policy"]
        commands = build_plan(policy, stage="merge", changed_paths=None)["test_commands"]
        with patch.object(integrations, "run_verification_command", return_value=(0, False)) as execute:
            for command in commands[-2:]:
                deliver.run_candidate_test(command, repo_root=self.hub.repo, log_path=self.log,
                                           timeout_sec=60, env_overrides={"OMB_DIFF_BASE": self.base})
                args = shlex.split(execute.call_args.args[0])
                self.assertEqual(args.count("docker"), 1)
                self.assertIn("none", args)
                self.assertIn("--read-only", args)
                self.assertIn("--label", args)
                self.assertNotIn("/bin/sh", args)
                self.assertIn(f"type=bind,src={self.hub.repo},dst=/candidate,readonly", args)
                if "unittest=assessment" in command:
                    self.assertIn(self.base + ":runner/scripts/assessment_unittest.py", args)
                else:
                    self.assertIn("test_experiment*.py", args)
                self.assertIsNone(deliver._experiment_container(command + " && echo unsafe",
                                                                self.hub.repo, self.base, "test", "mount"))

    def test_shell_start_error_keeps_original_log_and_allows_new_preflight(self):
        hub = self.hub
        hub.git("switch", "-q", "main")
        policy = hub.profile()
        policy["verification_policy"]["stages"]["merge"]["test_commands"] = [COMMAND]
        hub.base_sha = hub.commit(".omb-runner.json", json.dumps(policy))
        hub.git("switch", "-q", "-c", "missing-shell")
        sha = hub.commit("src/main.py", "value = 1")
        attempts = []

        def launch(command, **kw):
            self.assertEqual(command, COMMAND)
            attempts.append(kw["log_path"])
            raise FileNotFoundError("shell")

        with patch.object(integrations, "run_verification_command", side_effect=launch), patch.object(
                verifiers, "run_cli", side_effect=AssertionError("unverified")):
            code, first = hub.merge_review(sha)
            self.assertEqual((code, first.get("state")), (1, "BLOCKED"), first)
            code, second = hub.merge_review(sha)
            self.assertEqual((code, second.get("state")), (1, "BLOCKED"), second)
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(len(attempts), 2)
        for log in attempts:
            self.assertIn("FileNotFoundError", log.read_text())

    def test_unstarted_suite_cannot_supersede_a_confirmed_failure(self):
        hub = self.hub
        hub.git("switch", "-q", "main")
        policy = hub.profile()
        commands = [COMMAND, COMMAND.replace("examples", "not-started")]
        policy["verification_policy"]["stages"]["merge"]["test_commands"] = commands
        hub.base_sha = hub.commit(".omb-runner.json", json.dumps(policy))
        hub.git("switch", "-q", "-c", "mixed")
        sha = hub.commit("src/main.py", "value = 1")
        failed = ("test_files (feature.Adapter.test_files) ... FAIL\nFAIL: test_files (feature.Adapter.test_files)\n"
                  "Ran 1 test in 0.1s\n\nFAILED (failures=1)\n")

        def launch(command, **kw):
            kw["log_path"].write_text(failed if command == COMMAND else "did not start")
            return 1, False

        with patch.object(integrations, "run_verification_command", side_effect=launch) as launch_mock, patch.object(
                verifiers, "run_cli", side_effect=AssertionError("unverified")):
            code, first = hub.merge_review(sha)
            self.assertEqual((code, first.get("state")), (1, "BLOCKED"), first)
            code, second = hub.merge_review(sha)
            self.assertNotEqual(code, 0)
            self.assertEqual(first["run_id"], second["run_id"])
            self.assertEqual(launch_mock.call_count, 2)
