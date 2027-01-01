"""Exercise the installed-style entry point with isolated repositories and test keys."""
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import deliver, state_machine, store
from omb_runner.config import RunnerConfig

import test_deliver_loop as delivery_fixtures
import test_merge_policy_gate as fixtures

ROOT = Path(__file__).resolve().parents[2]


class EvidenceTest(IsolatedRunnerTestCase):
    def test_mixed_evidence_binds_log_and_screenshot(self):
        from tempfile import TemporaryDirectory
        from omb_runner.verifiers.gui import capture_digest

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [dict(status="passed", mode="browser_interaction", evidence=["page.png"]),
                    dict(status="passed", mode="automated_test", evidence=["test.log"])]
            (root / "page.png").write_bytes(b"image")
            log = root / "test.log"
            log.write_text("ok")
            before = capture_digest(rows, root)
            self.assertTrue(before)
            log.write_text("changed")
            self.assertNotEqual(before, capture_digest(rows, root))
            rows[0]["evidence"] = ["test.log"]
            self.assertIsNone(capture_digest(rows, root))


class MergeGuiTest(IsolatedRunnerTestCase):
    git = fixtures.MergePolicyGateTest.git
    commit = fixtures.MergePolicyGateTest.commit
    profile = fixtures.MergePolicyGateTest.profile
    merge_review = fixtures.MergePolicyGateTest.merge_review

    def runner(self, *args):
        proc = subprocess.run(
            [ROOT / "runner/bin/omb-runner", "--state-dir", self.state, "--db", self.state / "db", *args],
            env={**os.environ, "AGENT_MACHINERY_ROOT": str(ROOT),
                 "OMB_DEFAULT_READINESS": str(self.state / "no-readiness")}, capture_output=True, text=True,
        )
        self.assertTrue(proc.stdout, proc.stderr)
        return proc.returncode, json.loads(proc.stdout)

    def setUp(self):
        fixtures.MergePolicyGateTest.setUp(self)
        self.git("switch", "-q", "main")
        self.plan = dict(schema_version=1, stage="design", project_id="fixture", plan_id="reader",
                         task_id="pgr", target_surface="browser",
                         features=[dict(id="reader", required_modes=["browser_interaction"])],
                         cases=[dict(id="open", task_ref="tasks.md#1", feature_id="reader",
                                     owner="dogfood-eater", role="gui-background", mode="browser_interaction", steps=["Open page"],
                                     expected=["Page displayed"], preconditions=["Ready"])])
        self.commit("plan.json", json.dumps(self.plan))
        profile = self.profile()
        profile["invariant_rules"] = [dict(name="openspec_task_evidence", scope="push",
                                           when_paths=["openspec/**"], commands=["exit 1"], enforcement="warn")]
        policy = profile["verification_policy"]
        policy["documentation_paths"].append("openspec/**")
        policy["stages"]["merge"]["rules"] = [
            dict(name="reader", when_paths=["openspec/changes/pgr/**"],
                 verifiers=[dict(role="dogfood-eater", strategy="gui-external", acceptance_plan_path="plan.json")])]
        self.base_sha = self.commit(".omb-runner.json", json.dumps(profile))
        self.git("switch", "-q", "-C", "candidate")
        self.sha = self.commit("openspec/changes/pgr/tasks.md", "- [ ] External GUI acceptance")
        root = self.state / "merge-gui"
        self.folder = root / self.sha / "dogfood-eater"
        self.folder.mkdir(parents=True)
        self.key = self.state / "test-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.key], check=True)
        (root / "allowed_signers").write_text("dogfood-eater " + self.key.with_suffix(".pub").read_text())
        artifact = "sha256:" + "b" * 64
        (self.folder / "artifact-id").write_text(artifact)
        bound = dict(self.plan, stage="bound", revision=self.sha, artifact_id=artifact)
        plan_path = self.state / "bound.json"
        plan_path.write_text(json.dumps(bound))
        check = subprocess.check_output([ROOT / "common-tools/bin/omb-common", "acceptance-check",
                                         "--plan", plan_path])
        contract = json.loads(check)["result"]["case_contract_sha256"]["open"]
        self.report = {k: bound[k] for k in ("schema_version", "project_id", "plan_id", "task_id",
                                             "revision", "target_surface", "artifact_id")}
        self.report.update(base_sha=self.base_sha, evidence_verified=True, verdict="pass", cases=[
            dict(id="open", status="passed", owner="dogfood-eater", mode="browser_interaction",
                 revision=self.sha, artifact_id=artifact, contract_sha256=contract,
                 assignment_ref="fixture", result_ref="fixture", observed="Page displayed",
                 observed_at="2026-12-13T00:00:00Z", evidence=["fixture://screenshot"])])

    def sign(self, report):
        path = self.folder / "results.json"
        path.write_text(json.dumps(report))
        path.with_suffix(".json.sig").unlink(missing_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-n", "omb-merge-gui", "-f", self.key, path],
                       check=True)

    def blocked(self, sha):
        code, out = self.merge_review(sha)
        self.assertEqual((code, out.get("state")), (1, "BLOCKED"), out)
        self.assertFalse(out["gate_summary"]["passed"])
        self.assertEqual(out["gate_summary"]["failures"][0]["gate"], "merge_gui")
        return out["gate_summary"]["failures"][0]["reason"]

    def test_pr67_warn_push_and_done_pr_do_not_grant_merge(self):
        code, pr = self.runner("review", "--repo", str(self.repo), "--stage", "pr", "--base", self.base_sha)
        self.assertEqual((code, pr.get("state")), (0, "DONE"), pr)
        code, push = self.runner("verify-push", "--repo", str(self.repo), "--sha", self.sha)
        self.assertEqual((code, push.get("passed")), (0, True), push)
        self.assertEqual(push["warnings"][0]["rule"], "openspec_task_evidence")
        self.assertEqual(push["invariant_results"][0]["exit_code"], 1)
        self.blocked(self.sha)
        self.assertFalse(self.test_marker.exists())
        self.sign(self.report)
        code, out = self.merge_review(self.sha)
        self.assertEqual((code, out.get("state")), (0, "DONE"), out)
        self.assertTrue(out["gate_summary"]["passed"])
        self.assertEqual(out["gate_summary"]["checks"]["merge_gui"]["dogfood-eater"]["checked_sha"], self.sha)
        (self.folder / "results.json").write_text(json.dumps(self.report, indent=2))
        self.assertEqual(self.blocked(self.sha), "untrusted_gui_evidence")
        self.blocked(self.commit("docs/next.md", "new SHA"))

    def sign_candidate(self, candidate):
        candidate_folder = self.folder.parents[1] / candidate / "dogfood-eater"
        candidate_folder.mkdir(parents=True)
        artifact = self.report["artifact_id"]
        (candidate_folder / "artifact-id").write_text(artifact)
        bound_plan = self.state / "candidate-bound.json"
        bound_plan.write_text(json.dumps(dict(self.plan, stage="bound", revision=candidate, artifact_id=artifact)))
        checked = subprocess.check_output([ROOT / "common-tools/bin/omb-common", "acceptance-check",
                                           "--plan", bound_plan])
        contract = json.loads(checked)["result"]["case_contract_sha256"]["open"]
        case = dict(self.report["cases"][0], revision=candidate, contract_sha256=contract)
        with patch.object(self, "folder", candidate_folder):
            self.sign(dict(self.report, revision=candidate, cases=[case]))

    def test_gui_only_publisher_checks_signed_results_without_runner_databases(self):
        from test_lagrangian_gui_gate import gate

        candidate = self.git("commit-tree", "HEAD^{tree}", "-p", self.base_sha, "-p", self.sha, "-m", "merge")
        self.sign_candidate(candidate)
        local = self.state.parent / "local"
        (local / "merge-gui").mkdir(parents=True)
        args = self.base_sha, self.sha, candidate
        with patch.object(gate, "LOCAL", self.repo), patch.dict(os.environ, OMB_RUNNER_REMOTE_MIRROR_DIR=""):
            for path in [self.state / "missing.db", Path("relative.db")]:
                with self.subTest(path=path):
                    config = RunnerConfig.from_env(state_dir=self.state, db_path=path)
                    self.assertEqual(gate.evaluate(config, *args)[0], "success")
            os.environ["OMB_RUNNER_REMOTE_MIRROR_DIR"] = str(self.state)
            config = RunnerConfig.from_env(state_dir=local, db_path=local / "missing.db")
            self.assertEqual(gate.evaluate(config, *args)[0], "pending")
            (local / "merge-gui/allowed_signers").write_bytes((self.state / "merge-gui/allowed_signers").read_bytes())
            self.assertEqual(gate.evaluate(config, *args)[0], "success")
        self.assertFalse((local / "missing.db").exists())
        self.assertFalse((self.state / "missing.db").exists())

    def test_shared_publisher_requires_signed_gui_evidence_for_the_exact_merge_candidate(self):
        remote = self.state / "github-fixture"
        remote.mkdir()
        github = delivery_fixtures.FakeGitHubFixture(remote)
        origin = f"https://github.com/{github.repository}.git"
        deliver.clean_git(github.bare, "fetch", str(self.repo),
                          f"+{self.base_sha}:refs/heads/main", f"+{self.sha}:refs/heads/feature/pr14")
        candidate = github._compute_merge_sha()
        config = RunnerConfig.from_env(state_dir=self.state, db_path=self.state / "delivery.sqlite3")

        def local_transport(repo, *args, **kwargs):
            return deliver.clean_git(repo, *(str(github.bare) if arg == origin else arg for arg in args), **kwargs)

        # The signed result for the PR head cannot authorize publication for the merge candidate.
        self.sign(self.report)
        owner_dir = self.state / "ownership"
        with (closing(store.connect(config.db_path)) as conn,
              patch("omb_runner.pr_ownership.root", return_value=owner_dir),
              delivery_fixtures.fake_docker(remote / "bin"),
              patch.object(deliver, "authenticated_git", side_effect=local_transport),
              patch.object(deliver, "github_api", side_effect=github.fake_github_api)):
            opts = dict(pr=github.pr, github_repo=github.repository, no_fix=True, authorize=True)
            rejected = state_machine.start_deliver_run(conn, config, run_id="gui-rejected", **opts)
            self.assertEqual(rejected["state"], "BLOCKED", rejected)
            self.assertFalse(github.statuses)

            self.sign_candidate(candidate)
            published = state_machine.start_deliver_run(conn, config, run_id="gui-published", **opts)

        self.assertTrue((owner_dir / "owners.sqlite3").is_file())
        self.assertEqual(published["state"], "DONE", published)
        self.assertEqual(published["deliver_publication"]["published_shas"], [candidate])
        self.assertEqual([entry["state"] for entry in github.statuses], ["success"])

    def test_restored_evidence_retries_only_the_changed_evidence_failure(self):
        from omb_runner import merge_gui
        self.sign(self.report)
        original = merge_gui.check
        artifact = self.folder / "artifact-id"
        saved = artifact.read_bytes()

        def withdraw_after_check(*args, **kwargs):
            checks = original(*args, **kwargs)
            artifact.unlink(missing_ok=True)
            return checks

        with patch.object(self, "runner", fixtures.MergePolicyGateTest.runner.__get__(self)):
            with patch.object(merge_gui, "check", side_effect=withdraw_after_check):
                code, failed = self.merge_review(self.sha)
            self.assertEqual(code, 1, failed)
            self.assertEqual(failed["gate_summary"]["failures"], [
                {"gate": "merge_gui", "reason": "merge_gui_evidence_changed"}])
            artifact.write_bytes(saved)
            code, restored = self.merge_review(self.sha)
            self.assertEqual(code, 0, restored)
            self.assertNotEqual(failed["run_id"], restored["run_id"])
            self.assertEqual(self.merge_review(self.sha)[1]["run_id"], restored["run_id"])

    def test_untrusted_signer_and_withdrawn_build(self):
        self.sign(self.report)
        signers = self.state / "merge-gui/allowed_signers"
        original = signers.read_text()
        signers.write_text(original.replace("dogfood-eater", "code-reviewer"))
        self.assertEqual(self.blocked(self.sha), "untrusted_gui_evidence")
        signers.write_text(original)
        (self.folder / "artifact-id").write_text("sha256:" + "c" * 64)
        self.assertEqual(self.blocked(self.sha), "gui_artifact_id_mismatch")

    def test_dotted_external_role_requires_its_own_signed_evidence(self):
        from omb_runner import merge_gui
        from omb_runner.config import RunnerConfig

        def verify(role):
            spec = dict(role=role, strategy="gui-external", acceptance_plan_path="plan.json")
            return merge_gui.check(None, RunnerConfig.from_env(state_dir=self.state), str(self.repo),
                                   dict(base_sha=self.base_sha, candidate_sha=self.sha), {}, [spec])[role]

        self.sign(self.report)
        role = "audit.native"
        self.assertEqual(verify(role)["reason"], "missing_gui_evidence")
        self.folder.rename(self.folder.with_name(role))
        self.assertEqual(verify(role)["reason"], "untrusted_gui_evidence")
        allowed = self.state / "merge-gui/allowed_signers"
        allowed.write_text(allowed.read_text().replace("dogfood-eater", role))
        self.assertEqual(verify(role)["verdict"], "pass")
        for invalid in (".", "..", "bad/name"):
            with self.subTest(role=invalid):
                self.assertEqual(verify(invalid)["reason"], "missing_or_invalid_base_gui_contract")

    def test_mirror_cannot_supply_its_own_trust_anchor(self):
        from omb_runner import merge_gui
        from omb_runner.config import RunnerConfig

        self.sign(self.report)
        trust = self.state.parent / "local"
        (trust / "merge-gui").mkdir(parents=True)
        spec = dict(role="dogfood-eater", strategy="gui-external", acceptance_plan_path="plan.json")
        def verify():
            checks = merge_gui.check(None, RunnerConfig.from_env(state_dir=self.state), str(self.repo),
                                     dict(base_sha=self.base_sha, candidate_sha=self.sha), {}, [spec],
                                     trusted_state_dir=trust, deliver_repo_root=self.repo)
            return checks["dogfood-eater"]

        self.assertEqual(verify()["reason"], "missing_gui_evidence")
        signers = (self.state / "merge-gui/allowed_signers").read_text()
        (trust / "merge-gui/allowed_signers").write_text(signers.replace("dogfood-eater", "other"))
        self.assertEqual(verify()["reason"], "untrusted_gui_evidence")
        (trust / "merge-gui/allowed_signers").write_text(signers)
        self.assertEqual(verify()["verdict"], "pass")
        spec["strategy"] = "gui-design"
        self.assertEqual(verify()["reason"], "invalid_base_gui_contract")
        spec["strategy"] = "gui-external"
        for name, size in (("artifact-id", 1025), ("results.json", 2**21 + 1), ("results.json.sig", 65537)):
            path = self.folder / name
            original = path.read_bytes()
            with path.open("r+b") as file:
                file.truncate(size)
            self.assertEqual(verify()["reason"], "unverifiable_gui_evidence", name)
            path.write_bytes(original)
        spec["runner_gui_profile"] = "test"
        self.assertEqual(verify()["reason"], "untrusted_gui_mirror")

    def test_signed_but_incomplete_or_wrong(self):
        row = self.report["cases"][0]
        for change in [dict(unverified_items=["open"]), dict(verdict="fail"), dict(evidence_verified=False), dict(revision="a"*40),
                       dict(target_surface="native"), dict(artifact_id="sha256:"+"c"*64), dict(cases=[]),
                       dict(cases=[dict(row, contract_sha256="0"*64)]), dict(cases=[dict(row, evidence=[])]),
                       *[dict(cases=[dict(row, status=s)]) for s in ("failed", "skipped", "unverified")]]:
            with self.subTest(change=change):
                self.sign(dict(self.report, **change))
                self.blocked(self.sha)

    def test_candidate_cannot_remove_requirement_or_supply_plan(self):
        self.commit(".omb-runner.json", json.dumps(self.profile()))
        self.commit("plan.json", "{}")
        self.blocked(self.commit("results.json", json.dumps(self.report)))

    def test_unmatched_rule(self):
        self.git("switch", "-q", "-c", "other", self.base_sha)
        code, out = self.merge_review(self.commit("docs/notes.md", "unrelated"))
        self.assertEqual((code, out.get("state")), (0, "DONE"), out)
        self.assertNotIn("merge_gui", out["gate_summary"]["checks"])

    def test_registered_runner_check_requires_audited_gui_run(self):
        self._check_registered_gui("browser_interaction")

    def test_registered_visual_only_review_needs_no_click(self):
        self._check_registered_gui("web_visual")

    def test_registered_gui_binds_missing_owner_like_runner(self):
        self._check_registered_gui("browser_interaction", omit_owner=True)

    def _check_registered_gui(self, mode, omit_owner=False):
        import hashlib
        import test_gui_verifiers as gui
        self.git("switch", "-q", "-c", "local-base", self.base_sha)
        if omit_owner:
            self.plan["cases"][0].pop("owner")
            self.commit("plan.json", json.dumps(self.plan))
        if mode == "web_visual":
            self.plan["features"][0]["required_modes"] = [mode]
            self.plan["cases"][0]["mode"] = mode
            self.commit("plan.json", json.dumps(self.plan))
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-qm", "Remove general profile")
        self.base_sha = self.git("rev-parse", "HEAD")
        profile = self.profile()
        profile["verification_policy"]["stages"]["merge"]["verifiers"] = [
            dict(role="dogfood-eater", strategy="gui-external", acceptance_plan_path="plan.json",
                 runner_gui_profile="agy-neon-high")]
        policy_commit = self.commit(".omb-runner-merge.json", json.dumps(profile))
        self.git("switch", "-q", "-c", "local-candidate", self.base_sha)
        sha = self.commit("docs/target.md", "target")
        pin = self.state / "merge-policies" / (self.base_sha + ".json")
        pin.parent.mkdir()
        pin.write_text(json.dumps(dict(repository=str(self.repo.resolve()), policy_commit=policy_commit)))
        folder = self.folder.parents[1] / sha / "dogfood-eater"
        folder.mkdir(parents=True)
        binary = self.state / "app.bin"
        binary.write_bytes(b"synthetic GUI build")
        (folder / "artifact-id").write_text("sha256:" + hashlib.sha256(binary.read_bytes()).hexdigest())
        (folder / "source-run-id").write_text("separate-review")
        self.blocked(sha)
        agy = gui.GuiVerifiersE2ETest()._build_mock_agy(self.state / "mock", mode_script="""
shot = artifacts_dir / "open.png"
subprocess.run(["agent-desktop","snapshot","--app","Demo","-i"],check=True)
if bound_plan["cases"][0]["mode"] == "browser_interaction":
    subprocess.run(["agent-desktop","click","--app","Demo","@1"],check=True)
subprocess.run(["agent-desktop","screenshot","--app","Demo",str(shot)],check=True)
row = dict(id="open", status="passed", owner=bound_plan["cases"][0]["owner"], mode=bound_plan["cases"][0]["mode"],
           revision=cur_sha, artifact_id=artifact_id, contract_sha256=contracts["open"],
           assignment_ref="fixture", result_ref="fixture", observed="Page displayed",
           observed_at="2026-12-13T00:00:00Z", evidence=[str(shot)])
report = {k:bound_plan[k] for k in ("schema_version","plan_id","project_id","task_id","revision","artifact_id")}
results_out_path.write_text(json.dumps(dict(report,cases=[row])))
print(json.dumps(dict(conversation_id="fixture",structured_output=dict(role="gui-background",verdict="pass",
    checked_sha=cur_sha,findings=[],evidence=[str(shot)],unverified_items=[],next_action=None))))
""")
        catalog = self.state / "catalog.json"
        catalog.write_text(json.dumps({"profiles": [dict(id="agy-neon-high", executor="agy", model="mock",
            effort="high", environment="local", quota_group="mock", tools=["repository","shell"], availability="available")]}))
        linked = self.state / "linked-review"
        self.git("worktree", "add", "--detach", str(linked), sha)
        with patch.dict(os.environ, {"OMB_AGY_BIN": agy, "OMB_AGENT_DESKTOP_BIN": gui._make_mock_agent_desktop(self.state),
                                     "OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE": "0"}):
            code, review = self.runner("review", "--repo", str(linked), "--base", self.base_sha,
                "--catalog", str(catalog), "--run-id", "separate-review", "--verify-gui-background",
                "--gui-backend", "agent-desktop", "--gui-artifact-path", str(binary),
                "--acceptance-plan", str(self.repo / "plan.json"))
        self.assertEqual((code, review.get("state")), (0, "DONE"), review)
        self.assertIn("gui_receipt", review["verification_results"]["gui-background"])
        code, result = self.merge_review(sha)
        self.assertEqual((code, result.get("state")), (0, "DONE"), result)
        self.assertEqual(result["merge_candidate"]["policy_commit"], policy_commit)
        proof = result["gate_summary"]["checks"]["merge_gui"]["dogfood-eater"]
        from omb_runner import merge_gui
        candidate = self.state / "candidate"
        subprocess.run(["git", "clone", "-q", "--no-local", self.repo, candidate], check=True)
        config = RunnerConfig.from_env(state_dir=self.state)
        with closing(store.connect(self.state / "db")) as conn:
            specs = profile["verification_policy"]["stages"]["merge"]["verifiers"]
            args = conn, config, str(candidate), result["merge_candidate"], profile, specs
            self.assertEqual(merge_gui.check(*args), {"dogfood-eater": {"reason": "unverifiable_gui_evidence"}})
            self.assertEqual(merge_gui.check(*args, deliver_repo_root=str(self.repo.resolve())), {"dogfood-eater": proof})
        report = Path(proof["evidence"][0])
        shot = report.parent / "gui-artifacts/gui-background/open.png"
        before = shot.read_bytes()
        shot.write_bytes(b"changed")
        self.blocked(sha)
        shot.write_bytes(before)
        report.write_text("{}")
        self.blocked(sha)
