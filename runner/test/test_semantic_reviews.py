"""Offline CLI, state-machine and pinned review contracts. Never contact a provider."""
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import cli, integrations, semantic, state_machine, store
from omb_runner.acceptance_coverage import assess_coverage
from omb_runner.config import RunnerConfig
from omb_runner.egm_search import RevisionSearch, prefetch_candidates, write_reference_report
from omb_runner.egm_semantic import prioritize

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "semantic"


def fixture(preview, choices):
    answers = {}
    for key, label in choices.items():
        options = preview["options"][key]
        confidence = .95
        if isinstance(label, tuple):
            label, confidence = label
        answers[key] = {"type": "choice", "choice": label, "confidence": confidence,
                        "probabilities": {k: confidence if k == label else (1-confidence)/(len(options)-1)
                                          for k in options}}
    return {"request_sha256": preview["request_sha256"], "answers": answers}


class SemanticTests(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = RunnerConfig(state_dir=self.root / "state", db_path=self.root / "db")
        self.plan = EXAMPLES / "plan.json"
        self.req = EXAMPLES / "requirements.txt"

    def save(self, name, obj):
        path = self.root / name
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf8")
        return path

    def run_cli(self, *args):
        output = io.StringIO()
        with patch.object(RunnerConfig, "from_env", return_value=self.config), redirect_stdout(output):
            rc = cli.main([str(a) for a in args])
        self.assertFalse(self.config.db_path.exists())
        return rc, json.loads(output.getvalue())


class AcceptanceTests(SemanticTests):
    def test_legacy_selector_can_replay_offline_only(self):
        questions = {"plan_0": semantic.question("one", {"yes": "Yes", "no": "No"})}
        preview, _ = semantic.assess(self.config, {}, questions, binding={})
        saved = self.save("old.json", fixture(preview, {"plan_0": "yes"}))
        reply = {"model": "gemini-decision-1", "simulation": True, "execution_authorized": False,
                 "answers": {"plan_0": {"choice": "yes", "confidence": .95}}}
        with patch.object(semantic.subprocess, "run") as invoke:
            invoke.side_effect = [
                semantic.subprocess.CompletedProcess([], 0, stdout=json.dumps(reply).encode()),
                semantic.subprocess.CompletedProcess([], 0, stdout=json.dumps(dict(reply, simulation=False)).encode()),
            ]
            meta, answers = semantic.assess(self.config, {}, questions, binding={}, decision_file=saved)
            self.assertTrue(meta["simulation"])
            self.assertIsNone(meta["model"])
            self.assertEqual(answers["plan_0"]["choice"], "yes")
            invoke.assert_called_once()
            self.assertIn("--fixture", invoke.call_args.args[0])
            self.assertNotIn("--expected-model", invoke.call_args.args[0])
            meta, answers = semantic.assess(self.config, {}, questions, binding={}, live=True)
            self.assertIn("--expected-model", invoke.call_args.args[0])
            self.assertEqual(meta["status"], "unavailable")
            self.assertFalse(answers)

    def test_live_report_hash_replays_without_reusing_legacy_checkpoint(self):
        questions = {"plan_0": semantic.question("one", {"yes": "Yes", "no": "No"})}
        preview, _ = semantic.assess(self.config, {}, questions, binding={})
        cache = {"request_sha256": preview["request_sha256"], "response": None}
        reply = {"model": semantic.DECISION_MODEL, "simulation": False, "execution_authorized": False,
                 "answers": {"plan_0": {"choice": "yes", "confidence": .95}}}
        with patch.object(semantic, "_invoke", return_value=reply) as send:
            live, _ = semantic.assess(self.config, {}, questions, binding={}, live=True, live_cache=cache)
            send.assert_called_once()
        self.assertEqual(live["request_sha256"], preview["request_sha256"])
        self.assertNotEqual(cache["checkpoint_sha256"], live["request_sha256"])
        saved = self.save("live.json", dict(fixture(preview, {"plan_0": "yes"}), model=live["model"],
                                            request_sha256=live["request_sha256"]))
        replay, _ = semantic.assess(self.config, {}, questions, binding={}, decision_file=saved)
        self.assertEqual(replay["request_sha256"], live["request_sha256"])
        self.assertEqual(replay["status"], "evaluated")

    def test_fixture_model_comes_only_from_saved_metadata(self):
        questions = {"plan_0": semantic.question("one", {"yes": "Yes", "no": "No"})}
        preview, _ = semantic.assess(self.config, {}, questions, binding={})
        saved = fixture(preview, {"plan_0": "yes"})
        for model in (None, "gemini-decision-1", "gemini-decision-2", "manual"):
            if model:
                saved["model"] = model
            path = self.save("replay.json", saved)
            meta, answers = semantic.assess(self.config, {}, questions, binding={}, decision_file=path)
            self.assertEqual(meta["status"], "evaluated")
            self.assertEqual(meta["model"], model)
            self.assertEqual(answers["plan_0"]["choice"], "yes")

    def test_incompatible_live_selector_is_cached_per_request(self):
        questions = {"plan_0": semantic.question("one", {"yes": "Yes", "no": "No"})}
        cache = {}
        with patch.object(semantic.subprocess, "run") as invoke:
            invoke.return_value.returncode = 2
            for reused in (False, True):
                meta, answers = semantic.assess(self.config, {}, questions, binding={}, live=True, live_cache=cache)
                self.assertEqual(meta["reason"], "incompatible_selector")
                self.assertEqual(meta["reused"], reused)
                self.assertFalse(answers)
            invoke.assert_called_once()

    def test_order_changes_invalidate_both_fixture_and_checkpoint(self):
        questions = {key: semantic.question(key, {"yes": "Yes", "no": "No"}) for key in ("a", "b")}
        choices = dict.fromkeys(questions, "yes")
        preview, _ = semantic.assess(self.config, {}, questions, binding={})
        saved = self.save("ordered.json", fixture(preview, choices))
        response = {"simulation": False, "model": "gemini-decision-2", "execution_authorized": False,
                    "answers": {k: {"choice": v, "confidence": .95} for k, v in choices.items()}}
        for changed in (dict(reversed(list(questions.items()))),
                        {**questions, "a": semantic.question("a", {"no": "No", "yes": "Yes"})}):
            with self.assertRaisesRegex(ValueError, "request_sha256 mismatch"):
                semantic.assess(self.config, {}, changed, binding={}, decision_file=saved)
            cache = {"request_sha256": preview["request_sha256"], "response": None}
            with patch.object(semantic, "_invoke", return_value=response) as invoke:
                for packet, reused in ((questions, False), (questions, True), (changed, False)):
                    meta, _ = semantic.assess(self.config, {}, packet, binding={}, live=True, live_cache=cache)
                    self.assertEqual(meta["reused"], reused)
                    self.assertEqual(meta["status"], "evaluated")
                self.assertEqual(invoke.call_count, 2)

    def test_cli_finds_undeclared_feature_in_a_structurally_valid_plan(self):
        args = ("acceptance-coverage", "--requirements", self.req, "--plan", self.plan)
        with patch.object(semantic, "_invoke", side_effect=AssertionError):
            rc, preview = self.run_cli(*args)
        self.assertEqual((rc, preview["status"]), (0, "preview"))
        self.assertEqual(preview["question_count"], 4)
        self.assertEqual(preview["coverage_counts"], {"not_evaluated": 2})
        rc, result = self.run_cli(*args, "--decision-file", EXAMPLES / "fixture.json")
        self.assertEqual(rc, 0)
        self.assertEqual(result["coverage_counts"], {"covered": 1, "missing": 1})
        self.assertEqual(result["requirements"][0]["candidate_case_id"], "same-device")
        self.assertEqual(result["review_recommended"], ["L2"])
        self.assertTrue(result["advisory_only"] and result["simulation"])
        self.assertFalse(result["product_verified"] or result["evidence_verified"] or result["execution_authorized"])
        self.assertNotIn("passed", result)

    def test_replay_binds_inputs_and_cannot_be_used_live(self):
        changed = json.loads(self.plan.read_text())
        changed["plan_id"] = "different"
        plan = self.save("changed.json", changed)
        with patch.object(semantic, "_invoke", side_effect=AssertionError):
            for new_plan, live in ((plan, False), (self.plan, True)):
                with self.assertRaises(ValueError):
                    assess_coverage(self.config, self.req, new_plan, live=live, decision_file=EXAMPLES / "fixture.json")

    def bound(self):
        doc = json.loads(self.plan.read_text())
        doc.update(stage="bound", revision="a"*40, artifact_id="sha256:"+"b"*64)
        case = doc["cases"][0]
        case["owner"] = "sensitive-owner"
        case["task_ref"] = "sensitive-task"
        doc["cases"].append(dict(case, id="extra", required=False, steps=["optional-only"]))
        plan = self.save("bound.json", doc)
        rc, out, _ = integrations.acceptance_check(self.config, str(plan))
        self.assertEqual(rc, 0)
        result = {key: doc[key] for key in ("schema_version", "project_id", "plan_id", "task_id",
                                             "revision", "artifact_id")}
        result["cases"] = [dict(id=case["id"], owner=case["owner"], mode=case["mode"],
                                revision=doc["revision"], artifact_id=doc["artifact_id"], status="passed",
                                observed_at="2026-12-11T12:00:00+09:00", observed="Opened the app.",
                                evidence=["file:///private/sensitive-evidence"], assignment_ref="sensitive-assignment",
                                result_ref="sensitive-result",
                                contract_sha256=out["result"]["case_contract_sha256"][case["id"]])]
        return plan, result

    def test_observation_is_independent_of_expected_and_no_optional_owner_or_log_transmitted(self):
        plan, result = self.bound()
        path = self.save("results.json", result)
        req = self.save("req.json", {"requirements": [{"id": "resume", "text": "Resume from last page."}],
                                     "token": "private-token"})
        preview = assess_coverage(self.config, req, plan, path)
        self.assertEqual(preview["phase"], "reported_results")
        data = fixture(preview, {"plan_0": "covered", "case_0": "c0", "observed_0": "not_shown"})
        with patch.object(semantic, "_invoke", wraps=semantic._invoke) as call:
            report = assess_coverage(self.config, req, plan, path, decision_file=self.save("fixture.json", data))
        sent = call.call_args.args[1]["request"]["input"]
        self.assertIn("Opened the app.", sent)
        for name in ("sensitive-", "private-token", "optional-only", "same-device", "sha256:"):
            self.assertNotIn(name, sent)
        self.assertEqual(report["coverage_counts"], {"covered": 1})
        self.assertEqual(report["review_recommended"], ["resume"])
        self.assertEqual(report["requirements"][0]["observation"], "not_shown")
        self.assertFalse(report["evidence_verified"])

    def test_rejects_invalid_plans_and_unverified_or_wrong_build_before_model(self):
        plan, result = self.bound()
        invalid = self.save("invalid.json", {"cases": []})
        with patch.object(semantic, "_invoke", side_effect=AssertionError):
            for p, r in ((invalid, None), (self.plan, self.save("results.json", result)),
                         (plan, self.save("wrong.json", dict(result, revision="e"*40))),
                         (plan, self.save("unverified.json", dict(result, cases=[])))):
                with self.assertRaisesRegex(ValueError, "acceptance-check"):
                    assess_coverage(self.config, self.req, p, r, live=True)

    def test_never_treat_ambiguous_or_unmapped_as_covered(self):
        preview = assess_coverage(self.config, self.req, self.plan)
        raw = fixture(preview, {"plan_0": ("covered", .55), "case_0": "c0",
                                "plan_1": "covered", "case_1": "none"})
        result = assess_coverage(self.config, self.req, self.plan, decision_file=self.save("fixture.json", raw))
        self.assertEqual(result["coverage_counts"], {"uncertain": 2})
        del raw["answers"]["plan_0"]
        missing = assess_coverage(self.config, self.req, self.plan, decision_file=self.save("bad.json", raw))
        self.assertEqual(missing["status"], "unavailable")
        self.assertEqual(missing["coverage_counts"], {"not_evaluated": 2})

    def test_wrong_checker_identity_and_oversized_requests_never_reach_provider(self):
        rc, out, _ = integrations.acceptance_check(self.config, str(self.plan))
        self.assertEqual(rc, 0)
        with patch.object(semantic, "_invoke", side_effect=AssertionError):
            for change in ({"project_id": "different"}, {"phase": "reported_results"},
                           {"artifact_id": "unexpected"}, {"execution_authorized": True}):
                response = {**out, "result": {**out["result"], **change}}
                with patch.object(integrations, "acceptance_check", return_value=(0, response, "")):
                    with self.assertRaisesRegex(ValueError, "acceptance-check"):
                        assess_coverage(self.config, self.req, self.plan, live=True)
            large = self.save("large.json", {
                "requirements": [{"id": str(i), "text": "가"*4096} for i in range(18)]})
            code, result = self.run_cli("acceptance-coverage", "--requirements", large,
                                        "--plan", self.plan, "--live")
        self.assertEqual((code, result["status"]), (2, "input_too_large"))
        self.assertEqual(result["coverage_counts"], {"not_evaluated": 18})

    def test_duplicate_requirements_bad_file_and_bad_provider_do_not_report_coverage(self):
        req = self.save("dup.json", {"requirements": [{"id": "item", "text": "same"}]*2})
        symlink = self.root / "alias"
        symlink.symlink_to(self.req)
        with patch.object(semantic, "_invoke", side_effect=AssertionError):
            for path in (req, symlink):
                with self.assertRaises((OSError, ValueError)):
                    assess_coverage(self.config, path, self.plan, live=True)
        for failure in (ValueError("PRIVATE"), subprocess.TimeoutExpired("test", 1)):
            with patch.object(semantic, "_invoke", side_effect=failure):
                code, result = self.run_cli("acceptance-coverage", "--requirements", self.req,
                                            "--plan", self.plan, "--live")
            self.assertEqual((code, result["status"]), (2, "unavailable"))
            self.assertNotIn("PRIVATE", str(result))
            self.assertEqual(result["review_recommended"], ["L1", "L2"])


class EGMSemanticTests(SemanticTests):
    def setUp(self):
        super().setUp()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.root), *args], text=True).strip()
        git("init", "-q")
        (self.root / "guide.md").write_text(
            "The `default_limit` is 20.\nThe `can_publish` function always returns false.\n"
            "The `format_name` function returns uppercase text.\nThe `absent_flag` is mandatory.\n")
        (self.root / "product.py").write_text(
            "def default_limit():\n    return 20\n\ndef can_publish():\n    return True\n"
            "\ndef format_name(name):\n    return name.upper()\n")
        (self.root / "test_product.py").write_text(
            "assert default_limit() == 20\nassert can_publish() is True\n")
        git("add", ".")
        git("-c", "user.name=test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        self.sha = git("rev-parse", "HEAD")
        (self.root / "product.py").write_text("uncommitted-private-input\n")
        self.search = RevisionSearch(self.root, self.sha)
        self.args = ("egm-search", "--repo", self.root, "--revision", self.sha, "--document", "guide.md")

    def test_priority_is_bound_to_revision_and_reports_unmatched_without_guessing(self):
        rc, preview = self.run_cli(*self.args, "--preview")
        self.assertEqual(rc, 0)
        meta = preview["prefetched_search"]["semantic"]
        self.assertEqual(meta["question_count"], 3)
        replay = self.save("fixture.json", fixture(meta, {
            "egm_0": "supported", "egm_1": "contradicted", "egm_2": "test_gap"}))
        with patch.object(semantic, "_invoke", wraps=semantic._invoke) as call:
            rc, result = self.run_cli(*self.args, "--decision-file", replay)
        self.assertEqual(rc, 0)
        sent = call.call_args.args[1]["request"]["input"]
        self.assertNotIn("uncommitted-private-input", sent)
        self.assertNotIn(str(self.root), sent)
        self.assertIn("return True", sent)
        review = result["prefetched_search"]["semantic"]
        self.assertTrue(review["simulation"])
        self.assertEqual(review["revision"], self.sha)
        self.assertEqual([r["line"] for r in review["review_order"]], [2, 3, 4, 1])
        self.assertEqual(review["review_order"][2]["alignment"], "not_evaluated")
        self.assertEqual(review["review_order"][0]["implementation"][0]["path"], "product.py")
        self.assertNotIn("verdict", review)

    def test_missing_test_or_implementation_constrains_labels(self):
        rc, result = self.run_cli(*self.args, "--line", "3", "--term", "format_name", "--preview")
        self.assertEqual(rc, 0)
        replay = self.save("fixture.json", fixture(result["semantic"], {"egm_0": "supported"}))
        rc, result = self.run_cli(*self.args, "--line", "3", "--term", "format_name", "--decision-file", replay)
        self.assertEqual(rc, 0)
        self.assertEqual(result["semantic"]["review_order"][0]["alignment"], "insufficient")
        self.assertEqual(result["tests"], [])
        with patch.object(semantic, "_invoke", side_effect=AssertionError):
            rc, result = self.run_cli(*self.args, "--line", "4", "--term", "absent_flag", "--live")
        self.assertEqual(result["semantic"]["status"], "no_candidates")

    def test_line_mode_retains_lexical_results_and_ranks_files_separately(self):
        (self.root / "a.py").write_text("# can_publish is a documented flag\n")
        subprocess.run(["git", "-C", str(self.root), "add", "a.py"], check=True)
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "mention"], check=True)
        sha = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True).strip()
        query = ("egm-search", "--repo", self.root, "--revision", sha, "--document", "guide.md",
                 "--line", "2", "--term", "can_publish")
        rc, preview = self.run_cli(*query, "--preview")
        self.assertEqual(rc, 0)
        replay = self.save("answers.json", fixture(preview["semantic"], {
            "egm_0": "contradicted", "egm_1": "mention", "egm_2": "direct",
        }))
        rc, result = self.run_cli(*query, "--decision-file", replay)
        self.assertEqual(rc, 0)
        self.assertEqual([file["path"] for file in result["implementation"]], ["a.py", "product.py"])
        ranked = result["semantic"]["review_order"][0]["implementation"]
        self.assertEqual([file["path"] for file in ranked], ["product.py", "a.py"])

    def test_repeated_symbol_different_claims_and_sample_limit(self):
        lines = [f"Here the `default_limit` returns {n}." for n in range(28)]
        with patch.object(self.search, "document_lines", return_value=lines):
            ordinary = prefetch_candidates(self.search, ["guide.md"])
            reviewed = prefetch_candidates(self.search, ["guide.md"], config=self.config)
        self.assertEqual(len(ordinary["candidates"]), 1)
        self.assertEqual(reviewed["status"], "limit")
        self.assertEqual(len(reviewed["candidates"]), 24)
        self.assertEqual(reviewed["semantic"]["question_count"], 24)

    def test_checkpoint_reuses_only_identical_live_requests_including_on_failure(self):
        hit = self.search.search("guide.md", 2, ["can_publish"], [], 1)
        cache = {}
        def check():
            return prioritize(self.search, [hit], self.config, live=True, live_cache=cache)
        answer = {"model": "gemini-decision-2", "simulation": False, "execution_authorized": False,
                  "answers": {"egm_0": {"choice": "contradicted", "confidence": .96, "raw": "private"}},
                  "decision_usage": {"total_input_tokens": 521}, "raw": "private"}
        with patch.object(semantic, "_invoke", side_effect=[answer, OSError("private"), answer]) as send:
            first = check()
            self.assertFalse(first["reused"])
            self.assertNotIn("private", str(cache))
            self.assertNotIn("can_publish", str(cache))
            cache = json.loads(json.dumps(cache))
            replay = check()
            self.assertTrue(replay["reused"])
            self.assertEqual(first["review_order"], replay["review_order"])
            self.assertEqual(send.call_count, 1)
            preview = prioritize(self.search, [hit], self.config, live_cache=cache)
            self.assertEqual(preview["status"], "preview")
            hit["requirement"]["text"] = "A different claim."
            self.assertEqual(check()["status"], "unavailable")
            self.assertTrue(check()["reused"])
            self.assertEqual(send.call_count, 2)
            self.search.revision = hit["revision"] = "b" * 40
            self.assertFalse(check()["reused"])
            self.assertEqual(send.call_count, 3)

    def test_no_opt_in_and_provider_failure_preserve_lexical_results(self):
        with patch.object(semantic, "_invoke", side_effect=AssertionError):
            rc, ordinary = self.run_cli(*self.args)
            self.assertEqual(rc, 0)
            self.assertNotIn("prefetched_search", ordinary)
            default = prefetch_candidates(self.search, ["guide.md"])
            self.assertNotIn("semantic", default)
        path = self.root / "refs.json"
        with patch.object(semantic, "_invoke", side_effect=OSError("private")):
            _, enriched = write_reference_report(self.root, self.sha, ["guide.md"], path, live_config=self.config)
        self.assertEqual(enriched["semantic"]["status"], "unavailable")
        self.assertEqual(enriched["candidates"][:3], default["candidates"])
        self.assertEqual(json.loads(path.read_text())["prefetched_search"], enriched)
        self.assertNotIn("private", path.read_text())
        hit = dict(default["candidates"][0], revision="0" * 40)
        with self.assertRaisesRegex(ValueError, "revision mismatch"):
            prioritize(self.search, [hit], self.config, live=True)


class SelectorStatusTests(SemanticTests):
    def test_pause_exposes_reason_and_restoring_assigned_state_clears_the_hint(self):
        diagnostic = {"axes": ["needs_visual"], "action": "confirm_gui_requirement", "advisory_only": True}
        with closing(store.connect(self.config.db_path)) as db:
            run = store.create_run(db, run_id="test", plan_id="plan", task_id="task", repo_root=str(self.root),
                                   base_sha="a"*40, max_retries=0, now=1,
                                   context={
                                       "task_snapshot": {
                                           "task_id": "task", "title": "Selector pause",
                                           "goal": "Exercise selector clarification pause",
                                           "acceptance": ["pause reason and assigned restore are preserved"],
                                           "verification": [], "write_paths": []},
                                       "selector_input": {"task_id": "case"},
                                       "catalog_path": "catalog", "selector_state_path": "state"})
            run = store.commit_step(db, "test", next_state="PLAN_VALIDATED", reason="fixture",
                                    context=run["context"], now=2)
            with patch.object(integrations, "recommend_model", return_value=(2, {
                "status": "needs_clarification", "diagnostic": diagnostic, "policy_version": "4",
                "clarification_question": "Which behavior?", "reason_codes": ["spec_not_sufficiently_clear"],
                "simulation": True}, "")):
                state_machine._handle_plan_validated(db, self.config, run, lambda: 3)
            result = state_machine.build_summary(db, "test")
            self.assertEqual(result["state"], "PAUSED_APPROVAL")
            self.assertEqual(result["question"], "Which behavior?")
            self.assertEqual(result["selector_diagnostic"]["diagnostic"], diagnostic)
            self.assertTrue(result["selector_diagnostic"]["simulation"])
            item = store.load_run(db, "test")
            run = store.commit_step(db, "test", next_state="PLAN_VALIDATED", reason="test-resume",
                                    context=item["context"], now=4)
            with patch.object(integrations, "recommend_model", return_value=(0, {
                "status": "assigned", "selection": {"id": "test", "model": "test", "quota_group": "test"}}, "")):
                state_machine._handle_plan_validated(db, self.config, run, lambda: 5)
            self.assertNotIn("selector_diagnostic", state_machine.build_summary(db, "test"))
            self.assertIsNone(state_machine.build_summary(db, "test")["question"])
