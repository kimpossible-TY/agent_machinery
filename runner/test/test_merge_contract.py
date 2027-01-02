"""Adversarial receipt mutations and crash boundaries common to all publishers."""
from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from merge_evidence_fixture import packet
from omb_runner import merge_contract as contract
from omb_runner import pr_ownership as own
from omb_runner import pr_publication as pub


class MergeContractTest(unittest.TestCase):
    def setUp(self):
        self.c = SimpleNamespace(base="a"*40, head="b"*40, merge="c"*40)
        self.target = dict(base=self.c.base, head=self.c.head, candidate=self.c.merge)
        self.subject = dict(**self.target, policy="d"*64)
        self.preview, self.result = packet(self.c, self.subject["policy"])

    def check(self, result, code=0):
        return contract.classify(code, result, self.preview, **self.subject)

    def test_partial_or_stale_evidence_is_never_a_defect_or_pass(self):
        self.assertEqual(self.check(self.result), "success")
        for path, new in [
            ("merge_candidate.merge_findings_version", None),
            ("merge_candidate.merge_findings_version", 2.0),
            ("merge_candidate.candidate_sha", self.c.head),
            ("merge_candidate.policy_sha256", "e"*64),
            ("base_sha", self.c.head), ("current_sha", self.c.head),
            ("verification_plan.verification_specs", []), ("verification_plan.stage", "pr"),
            ("verification_plan.test_commands", []),
            ("verification_results", {}),
            ("verification_results.code-reviewer.checked_sha", self.c.head),
            ("verification_results.code-reviewer.review_base_sha", self.c.head),
            ("verification_results.code-reviewer.evidence", []),
            ("verification_results.code-reviewer.unverified_items", ["missing path"]),
            ("verification_results.code-reviewer.synthesizer_skipped", True),
            ("verification_results.code-reviewer.merge_findings_version", 1),
            ("gate_summary.checks.verification", []), ("gate_summary.checks.verifying", {}),
            ("gate_summary.checks.repo_status.dirty", True), ("run_id", ""),
        ]:
            result = deepcopy(self.result)
            parent = result
            *keys, last = path.split(".")
            for key in keys:
                parent = parent[key]
            if new is None:
                del parent[last]
            else:
                parent[last] = new
            with self.subTest(path=path), self.assertRaises(contract.Recheck):
                self.check(result)
            result.update(state="BLOCKED")
            result["gate_summary"].update(passed=False, failures=[{"gate": "verifying", "verdict": "missing"}])
            with self.subTest(path=path, negative=True), self.assertRaises(contract.Recheck):
                self.check(result, 1)

    def test_cache_and_required_gui(self):
        ctx = self.result
        ctx["verification_specs"] = ctx["verification_plan"]["verification_specs"]
        self.assertFalse(contract.stale_checkpoint(ctx, completed=True))
        for key in ("checks", "passed", "failures"):
            broken = deepcopy(ctx)
            del broken["gate_summary"][key]
            self.assertTrue(contract.stale_checkpoint(broken, completed=True))
        for obj in self.preview, ctx:
            obj["verification_plan"]["verification_specs"][0]["strategy"] = "gui-external"
        with self.assertRaises(contract.Recheck):
            self.check(ctx)
        gui = dict(checked_sha=self.c.merge, evidence=["result.json"], verdict="pass", unverified_items=[])
        checks = ctx["gate_summary"]["checks"]
        checks["merge_gui"] = {"code-reviewer": gui}
        ctx["merge_candidate"]["gui_sha256"] = contract.digest(checks["merge_gui"])
        self.assertEqual(self.check(ctx), "success")
        gui["evidence"] = ["other.json"]
        with self.assertRaises(contract.Recheck):
            self.check(ctx)
        self.assertTrue(contract.stale_checkpoint(ctx, completed=True))

    def test_required_design_needs_the_original_independent_gui_evidence(self):
        ctx = self.result
        ctx["verification_specs"] = ctx["verification_plan"]["verification_specs"]
        for obj in self.preview, ctx:
            obj["verification_plan"]["verification_specs"][0]["strategy"] = "gui-design"
        gui = dict(checked_sha=self.c.merge, evidence=["design.json"], verdict="pass", unverified_items=[])
        checks = ctx["gate_summary"]["checks"]
        checks["merge_gui"] = {"code-reviewer": gui}
        ctx["merge_candidate"]["gui_sha256"] = contract.digest(checks["merge_gui"])
        self.assertEqual(self.check(ctx), "success")
        self.assertFalse(contract.stale_checkpoint(ctx, completed=True))
        del checks["merge_gui"]
        with self.assertRaises(contract.Recheck):
            self.check(ctx)
        self.assertTrue(contract.stale_checkpoint(ctx, completed=True))

    def test_preflight_must_match_commands_logs_and_return_code(self):
        row = self.result["gate_summary"]["checks"]["verification"][0]
        for name, value in (("command", "true"), ("exit_code", False), ("timed_out", True),
                            ("exit_code", 1), ("log_path", ""), ("test_log", {"status": "ok"})):
            with patch.dict(row, {name: value}), self.assertRaises(contract.Recheck):
                self.check(self.result)
        for item in self.preview, self.result:
            item["verification_plan"]["test_commands"] = ["python -m unittest"]
        row["command"] = "python -m unittest"
        with self.assertRaises(contract.Recheck):
            self.check(self.result)
        stats = dict(exit_code=0, format="unittest", tests=1, counts={"skipped": 1}, test_status="passed")
        row["test_log"] = dict(status="ok", result=stats)
        with self.assertRaises(contract.Recheck):
            self.check(self.result)
        stats["test_skips"] = 0
        self.assertEqual(self.check(self.result), "success")
        for bad_count in (1, 2, -1, None, False, "0"):
            with patch.dict(stats, test_skips=bad_count), self.assertRaises(contract.Recheck):
                self.check(self.result)
        del stats["test_skips"]
        stats["counts"] = {}
        self.assertEqual(self.check(self.result), "success")
        with self.assertRaises(contract.Recheck):
            self.check(self.result, False)

    def test_partial_negative_cannot_publish_or_mask_other_missing_evidence(self):
        role = "code-reviewer"
        result = self.result
        result["state"] = "BLOCKED"
        gate = result["gate_summary"]
        proof = result["verification_results"][role]
        proof.update(role=role, verdict="fail", findings=["BLOCKER: file:1 | incorrect result"],
                     unverified_items=["integration case outstanding"])
        gate["checks"]["verifying"][role] = deepcopy(proof)
        failure = dict(gate="verifying", role=role, verdict="fail", findings=proof["findings"],
                       unverified_items=proof["unverified_items"], evidence=proof["evidence"])
        gate.update(passed=False, failures=[failure])

        def partial():
            return contract.repair_review(1, result, self.preview, **self.subject)

        self.assertEqual(partial(), proof)
        with self.assertRaises(contract.PartialReview):
            contract.Receipt.issue(1, result, self.preview, **self.subject)
        for change in (dict(checked_sha=self.c.head), dict(review_base_sha=self.c.head),
                       dict(incomplete_reason="truncated"), dict(synthesizer_skipped=True),
                       dict(merge_findings_version=1), dict(evidence=[]), dict(findings=[]),
                       dict(unverified_items=[""]), dict(verdict="pass"), dict(verdict="unverified")):
            with self.subTest(change=change), patch.dict(proof, change), \
                    patch.dict(gate["checks"]["verifying"][role], change), self.assertRaises(contract.Recheck):
                partial()
        with patch.dict(failure, unverified_items=[]), self.assertRaises(contract.Recheck):
            partial()
        with patch.dict(gate, failures=[failure, {"gate": "other"}]), self.assertRaises(contract.Recheck):
            partial()
        row = gate["checks"]["verification"][0]
        for change in (dict(exit_code=1), dict(timed_out=True), dict(log_path="")):
            with patch.dict(row, change), self.assertRaises(contract.Recheck):
                partial()
        for item in (result, self.preview):
            item["verification_plan"]["verification_specs"].append(dict(role="tester", strategy="standard"))
        with self.assertRaises(contract.Recheck):
            partial()

    def test_partial_review_requires_matching_raw_source_findings(self):
        from omb_runner.verifiers.merge_findings import corroborated_findings
        item = "BLOCKER: scripts/run.sh:213,238-250 | removes an unrelated instance"
        first = dict(verdict="fail", findings=["BLOCKER: scripts/run.sh:213 | deletes an existing VM"])
        second = dict(verdict="pass", findings=[])
        synth = dict(verdict="fail", findings=[item, "BLOCKER: finder1: incomplete or unsuccessful review"])
        stages = dict(finder1=first, finder2=second, synth=synth)
        paths = {"scripts/run.sh"}
        self.assertEqual(corroborated_findings(stages, paths), [item])
        self.assertEqual(corroborated_findings(stages, {"other.sh"}), [])
        for bad in ("BLOCKER: finder1: incomplete or unsuccessful review", "review_status=incomplete: timeout",
                    "BLOCKER: scripts/run.sh:2130 | incorrect return code", item.replace("BLOCKER", "NIT"),
                    item.replace("BLOCKER", "SHOULD_FIX"), item + "\nsecond line", "BLOCKER: scripts/run.sh:213"):
            with self.subTest(bad=bad), patch.dict(first, findings=[bad]):
                self.assertEqual(corroborated_findings(stages, paths), [])
        with patch.dict(first, verdict="pass"):
            self.assertEqual(corroborated_findings(stages, paths), [])

    def test_confirmed_rejection_is_bound_to_the_same_verdict_and_shas(self):
        result = self.result
        gate = result["gate_summary"]
        proof = result["verification_results"]["code-reviewer"]
        proof.update(verdict="fail", findings=["BLOCKER: file:1 wrong result"])
        gate["checks"]["verifying"]["code-reviewer"] = proof
        result["state"] = "BLOCKED"
        gate.update(passed=False, failures=[dict(gate="verifying", role="code-reviewer",
                                                verdict="fail", findings=proof["findings"])])
        receipt = contract.Receipt.issue(1, result, self.preview, **self.subject)
        receipt.check(**self.target, state="failure")
        with self.assertRaises(contract.Recheck):
            receipt.check(**self.target, state="success")
        with self.assertRaises(contract.Recheck):
            receipt.check(**dict(self.target, head="d"*40), state="failure")
        for key, value in (("synthesizer_skipped", True), ("unverified_items", ["one"]),
                           ("findings", []), ("merge_findings_version", 1)):
            with patch.dict(proof, {key: value}), self.assertRaises(contract.Recheck):
                self.check(result, 1)


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.c = SimpleNamespace(base="a"*40, head="b"*40, merge="c"*40)
        self.target = dict(base=self.c.base, head=self.c.head, candidate=self.c.merge)
        self.scope = own.Scope(42, 28)
        self.repo = "owner/repo"
        self.statuses = []
        self.lose = False
        self.enterContext(patch.dict(os.environ, OMB_VM_CAPACITY="0", OMB_RUNNER_REMOTE_WORKER="0"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(own, "root", return_value=root / "owner"))
        preview, result = packet(self.c, "d"*64)
        self.receipt = contract.Receipt.issue(0, result, preview, **self.target, policy="d"*64)

    def github(self, endpoint, *args):
        if endpoint == "repos/" + self.repo:
            return dict(id=42, full_name=self.repo)
        if "/commits/" in endpoint:
            return [s for s in reversed(self.statuses) if s["sha"] in endpoint]
        self.assertIn("/statuses/", endpoint)
        obj = dict(args[i+1].split("=", 1) for i, arg in enumerate(args) if arg == "-f")
        obj.update(sha=endpoint.split("/")[-1], id=len(self.statuses) + 1, creator=dict(login="owner"))
        self.statuses.append(obj)
        if self.lose:
            raise TimeoutError()
        return obj

    def publish(self, sha):
        return pub.publish_status(self.repo, 28, sha=sha, state="success", **self.target,
                                  validate=lambda: None, github=self.github)

    def claim(self, generation=None):
        return self.scope.claim("publisher", run_key="state", detached=True, takeover=generation)

    def bind(self):
        pub.bind_review(self.receipt, **self.target, state="success")

    def test_valid_owner_without_current_review_cannot_post(self):
        with self.claim():
            with self.assertRaises(own.OwnershipError):
                self.publish(self.c.merge)
            self.bind()
            with self.assertRaises(own.OwnershipError):
                self.publish(self.c.head)
        self.assertEqual(self.statuses, [])

    def test_lost_response_and_partial_pair_never_duplicate_a_post(self):
        for lost in (True, False):
            with self.subTest(lost=lost):
                self.scope = own.Scope(42, 28)
                self.statuses.clear()
                first = self.scope.inspect().get("generation", 0) + 1
                self.lose = lost
                with self.claim():
                    self.bind()
                    if lost:
                        with self.assertRaises(TimeoutError):
                            self.publish(self.c.merge)
                    else:
                        self.publish(self.c.merge)
                with self.assertRaises(own.OwnershipError), self.claim(first):
                    self.fail("unresolved transfer")
                before = self.scope.inspect()
                observe = lambda op: pub.observe_effect(self.scope, op, self.github)
                if lost:
                    self.scope.reconcile(first, before["pending"]["id"], observe)
                partial = self.scope.inspect()["publication"]
                with self.assertRaises(own.OwnershipError), self.claim(first):
                    self.fail("partial status pair")
                self.scope.reconcile_pair(first, partial["first_op"]["id"], observe)
                for other, digest in (("other-db", partial["digest"]), ("state", "f" * 64)):
                    with self.assertRaises(own.OwnershipError), self.scope.claim(
                            "publisher", run_key=other, detached=True, takeover=first, partial_review=digest):
                        self.fail("partial publication transferred to unrelated database or review")
                self.lose = False
                with self.claim(first):
                    self.bind()
                    self.publish(self.c.merge)
                    self.publish(self.c.head)
                    self.publish(self.c.head)
                last = self.scope.inspect()["publication"]
                self.assertEqual([last["candidate_status"], last["head_status"]], [1, 2])
                self.assertEqual([s["sha"] for s in self.statuses], [self.c.merge, self.c.head])
                # Independent registry for the second crash point.
                self.enterContext(patch.object(own, "root", return_value=own.root().parent / "fresh"))

    def test_other_repo_rechecks_both_status_ids_before_merge(self):
        with self.claim():
            self.bind()
            self.publish(self.c.merge)
            self.publish(self.c.head)
        for index, state in ((0, "failure"), (1, "success")):
            self.statuses.append(dict(self.statuses[index], id=3, state=state))
            with self.subTest(index=index), self.claim(), self.assertRaises(own.OwnershipError):
                pub.merge(self.repo, 28, **self.target, method="merge", validate=lambda: None,
                          transmit=lambda: self.fail("replaced status"), github=self.github)
            self.statuses.pop()
        with self.claim():
            result = pub.merge(self.repo, 28, **self.target, method="merge", validate=lambda: None,
                               transmit=lambda: {"merged": True, "sha": "e"*40}, github=self.github)
            self.assertTrue(result["merged"])

    def test_merge_verifies_persisted_receipt_and_latest_ci_attempt(self):
        with self.claim():
            self.bind()
            self.publish(self.c.merge)
            with self.assertRaises(own.OwnershipError):
                pub.merge(self.repo, 28, **self.target, method="merge", validate=lambda: None,
                          transmit=lambda: self.fail("missing head"), github=self.github)
            self.publish(self.c.head)
        with self.claim(), patch.object(pub, "PROJECT", self.repo), patch.object(pub, "require_strict_main"):
            with patch.object(pub, "require_final_ci", return_value={"run_id": 41, "attempt": 3}) as ci:
                pub.merge(self.repo, 28, **self.target, method="merge", validate=lambda: None,
                          transmit=lambda: {"merged": True, "sha": "e"*40}, github=self.github)
                self.assertEqual(ci.call_args.kwargs["status_ids"], [1, 2])
        history = self.scope.inspect(history=True)["history"]
        self.assertIn({"run_id": 41, "attempt": 3}, [entry["detail"] for entry in history if entry["event"] == "final_ci"])
