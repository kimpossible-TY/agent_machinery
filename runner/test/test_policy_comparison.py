"""End-to-end comparison import with local commits, fixture transcripts and simulated reviews."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
from unittest.mock import patch

from omb_runner import integrations, merge_comparison, verifiers
from runner_test_case import IsolatedRunnerTestCase
import test_merge_policy_gate as fixtures


def digest(text):
    return sha256(text.encode()).hexdigest()


PASS = "test_one (Example.test_one) ... ok\n\nRan 1 test in 0.4s\n\nOK\n"
FAIL = ("test_two (Example.test_two) ... FAIL\nFAIL: test_two (Example.test_two)\n"
        "AssertionError: 1 != 0\n\nRan 1 test in 0.2s\n\nFAILED (failures=1)\n")
IMAGE = "python@sha256:" + "2" * 64


class Comparison(IsolatedRunnerTestCase):
    def setUp(self):
        h = self.hub = fixtures.MergePolicyGateTest()
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.git("switch", "-q", "-c", "reference")
        reference = h.commit("src/feature.py", "n = 1")
        h.git("switch", "-q", "candidate")
        script = "runner/check.py"
        h.commit(script, "raise ValueError('not for direct execution')")
        commands = [f"docker run {IMAGE} unit", f"docker run {IMAGE} {script}"]
        profile = h.profile()
        profile["verification_policy"]["stages"]["merge"]["test_commands"] = commands
        self.head = h.commit(".omb-runner.json", json.dumps(profile))
        combined = h.git("merge-tree", "--write-tree", self.head, reference)
        h.git("switch", "-q", "main")
        h.git("merge", "-q", "--no-ff", "--no-edit", self.head)
        self.sha = h.git("rev-parse", "HEAD")
        contract = dict(version=1, base_sha=h.base_sha, reference_sha=reference, image=IMAGE, script=script,
                        script_sha256=digest((h.repo/script).read_text()), controls=[], review_topics=["stale logs"])
        self.packet = dict(contract=contract, head_sha=self.head, combined_tree=combined,
                           profile_sha256=digest(json.dumps(profile)), results=[])
        for index, (command, log) in enumerate(zip(commands, [PASS, FAIL])):
            pinned = log.replace("0.4s", "0s").replace("0.2s", "0s")
            contract["controls"].append(dict(name=("positive","negative")[index], tests=1, failures=index,
                                              command_sha256=digest(command), transcript_sha256=digest(pinned)))
            self.packet["results"].append(dict(log=log, log_sha256=digest(log), exit_code=index,
                                               command_sha256=digest(command), timed_out=False))
        directory = h.state.parent.resolve() / "controls"
        directory.mkdir(mode=0o700)
        self.path = directory / (self.head + ".json")
        self.write(self.packet)
        self.selection = {str(h.repo.resolve()): dict(directory=str(directory),
                                                    contract_sha256=integrations.canonical_digest(contract))}
        self.enterContext(patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(self.selection)}))

    def write(self, packet):
        self.path.write_text(json.dumps(packet))
        self.path.chmod(0o600)

    def preview(self):
        return self.hub.merge_review(self.sha, "--preview-policy")

    def test_separate_context_reaches_all_three_reviews_and_keeps_base_checks(self):
        code, preview = self.preview()
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["verification_plan"]["test_commands"], [self.hub.test_command])
        self.assertFalse(self.hub.test_marker.exists())
        with patch.object(verifiers, "_run_fresh_verifier_cli", wraps=verifiers._run_fresh_verifier_cli) as cli:
            code, result = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0)
        self.assertEqual(len(cli.call_args_list), 3)
        for call in cli.call_args_list:
            prompt = call.args[4]
            self.assertIn(self.packet["contract"]["reference_sha"], prompt)
            self.assertIn(self.packet["combined_tree"], prompt)
            self.assertIn("예상한 단언 실패 1건", prompt)
            self.assertIn("stale logs", prompt)
        self.assertEqual(result["merge_candidate"], preview["merge_candidate"])
        checks = result["gate_summary"]["checks"]
        self.assertEqual([r["command"] for r in checks["verification"]], [self.hub.test_command])
        summary = checks["merge_comparison"]
        self.assertEqual(integrations.canonical_digest(summary), preview["merge_candidate"]["comparison_sha256"])
        self.assertEqual(summary["candidate_sha"], self.sha)
        self.assertEqual(summary["head_sha"], self.head)
        self.assertEqual([c["exit_code"] for c in summary["controls"]], [0,1])
        self.assertNotIn("AssertionError", json.dumps(summary))
        self.assertEqual(self.hub.git("status","--porcelain"), "")
        self.assertEqual(self.hub.runner("resume", "--run-id", result["run_id"])[1]["state"],"DONE")
        modified = deepcopy(self.packet)
        row = modified["results"][0]
        row["log"] = PASS.replace("0.4s", "0.9s")
        row["log_sha256"] = digest(row["log"])
        self.write(modified)
        self.assertNotEqual(self.preview()[1]["merge_candidate"], preview["merge_candidate"])
        resumed = self.hub.runner("resume", "--run-id", result["run_id"])
        self.assertEqual(resumed[1].get("error"), "stale_merge_comparison")
        self.path.unlink()
        for code, rejected in (self.hub.runner("resume", "--run-id", result["run_id"]), self.preview()):
            self.assertEqual((code,rejected.get("error")), (2,"invalid_merge_comparison"))

    def test_binding_does_not_affect_another_checkout_or_reuse_unbound_run(self):
        with patch.dict(os.environ, {merge_comparison.VARIABLE: '{"other": {}}'}):
            code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0)
        self.assertNotIn("comparison_sha256", first["merge_candidate"])
        code, next_run = self.hub.run_deep_review(self.sha)
        self.assertEqual(code,0)
        self.assertNotEqual(first["run_id"], next_run["run_id"])

    def test_wrong_inputs_missing_results_and_changed_expectations_are_not_evidence(self):
        for key, value in (("head_sha",self.sha),("combined_tree","0"*40),("profile_sha256","0"*64),
                           ("results",[]),("contract",dict(self.packet["contract"], reference_sha=self.sha))):
            with self.subTest(key=key):
                self.write(dict(self.packet, **{key:value}))
                self.assertEqual(self.preview()[1].get("error"), "invalid_merge_comparison")
        for key, value in (("timed_out",True),("exit_code",2),("exit_code",True),("log_sha256","0"*64),
                           ("command_sha256","1"*64),("log",FAIL.replace("1 != 0","2 != 0"))):
            with self.subTest(key=key):
                changed = deepcopy(self.packet)
                row = changed["results"][1]
                row[key] = value
                if key == "log":
                    row["log_sha256"] = digest(value)
                self.write(changed)
                self.assertEqual(self.preview()[1].get("error"), "invalid_merge_comparison")
        self.assertFalse(self.hub.test_marker.exists())
        self.write(self.packet)
        self.path.chmod(0o644)
        self.assertEqual(self.preview()[1].get("error"), "invalid_merge_comparison")

    def test_even_pinned_errors_skips_or_unselected_commands_cannot_qualify(self):
        for log in (FAIL.replace("failures=1","errors=1"), PASS.replace("OK","OK (skipped=1)"), "startup error"):
            packet = deepcopy(self.packet)
            packet["results"][1].update(log=log,log_sha256=digest(log))
            packet["contract"]["controls"][1]["transcript_sha256"] = digest(
                log.replace("0.2s","0s").replace("0.4s","0s"))
            self.reject_pinned(packet)
        for field,value in (("base_sha",self.head),("script_sha256","a"*64),("image","other@sha256:"+"4"*64)):
            packet = deepcopy(self.packet)
            packet["contract"][field] = value
            self.reject_pinned(packet)
        packet = deepcopy(self.packet)
        for row in (packet["results"][0],packet["contract"]["controls"][0]):
            row["command_sha256"] = "8"*64
        self.reject_pinned(packet)

    def test_reference_cannot_replace_policy_or_pinned_test_script(self):
        h = self.hub
        for i, path in enumerate(("runner/check.py", ".omb-runner.json")):
            with self.subTest(path=path):
                h.git("switch", "-q", "-c", f"modified-{i}", self.head)
                reference = h.commit(path, "{}")
                h.git("switch", "-q", "main")
                packet = deepcopy(self.packet)
                packet["contract"]["reference_sha"] = reference
                packet["combined_tree"] = h.git("merge-tree", "--write-tree", self.head, reference)
                self.reject_pinned(packet)

    def reject_pinned(self, packet):
        self.write(packet)
        selection = deepcopy(self.selection)
        selection[str(self.hub.repo.resolve())]["contract_sha256"] = integrations.canonical_digest(packet["contract"])
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}):
            self.assertEqual(self.preview()[1].get("error"), "invalid_merge_comparison")
