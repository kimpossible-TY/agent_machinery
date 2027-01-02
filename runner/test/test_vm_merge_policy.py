import fcntl
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
VM = runpy.run_path(str(ROOT / "bin/omb-vm-merge-gate"))
GATE = VM["publisher"](ROOT.parent)


STRICT = [{"type": "required_status_checks", "ruleset_id": 123, "parameters": {
    "strict_required_status_checks_policy": True, "required_status_checks": [{"context": GATE.CONTEXT}]}}]
ENFORCED = {"enforcement": "active", "target": "branch", "bypass_actors": []}


class VMMergeTests(unittest.TestCase):
    def setUp(self):
        self.c = GATE.Candidate("a"*40, "b"*40, "c"*40)
        self.req = VM["request_for"](1, self.c, "d"*64)
        from merge_evidence_fixture import packet
        self.preview, self.result = packet(self.c, self.req["policy"])
        self.proof = self.result["verification_results"]["code-reviewer"]
        self.packet = dict(request=dict(self.req), result=self.result, exit_code=0)

    def accept(self):
        return VM["accept"](GATE, self.req, self.c, self.preview, self.packet)

    def test_binds_trusted_local_plan_and_environment(self):
        self.assertEqual(self.accept(), ("success", "merge-1"))
        for section, key, value in [
            (self.packet["request"], "machine", "arm64"),
            (self.packet["request"], "head", "e"*40),
            (self.result["merge_candidate"], "policy_sha256", "0"*64),
            (self.result["verification_plan"], "verification_specs", []),
            (self.result, "current_sha", self.c.head),
            (self.proof, "checked_sha", self.c.head),
            (self.proof, "unverified_items", ["x"]),
            (self.proof, "synthesizer_skipped", True),
            (self.proof, "merge_findings_version", 0),
            (self.proof, "evidence", []),
            (self.proof, "verdict", "fail"),
        ]:
            with self.subTest(key=key), patch.dict(section, {key: value}), self.assertRaises(ValueError):
                self.accept()
        for key, value in [("exit_code", 10), ("exit_code", 1)]:
            with patch.dict(self.packet, {key: value}), self.assertRaises(GATE.GateError):
                self.accept()

    def test_pause_is_not_a_publishable_verdict(self):
        for state, code in (("PAUSED_QUOTA", 10), ("PAUSED_APPROVAL", 11)):
            with patch.dict(self.packet, exit_code=code), patch.dict(self.result, state=state):
                self.assertEqual(self.accept(), (state, "merge-1"))

    def test_overlapping_dispatch_cannot_start_same_candidate(self):
        with tempfile.TemporaryDirectory() as d, patch("platform.system", return_value="Linux"), \
             patch("platform.machine", return_value="x86_64"):
            root = Path(d)
            with (root / (self.c.merge + ".lock")).open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    VM["once"](root, self.req)

    def test_ssh_failure_does_not_run_locally(self):
        with patch("subprocess.run", side_effect=TimeoutError) as run:
            with self.assertRaises(TimeoutError):
                VM["dispatch"]("trusted", None, self.req)
            self.assertEqual(run.call_count, 1)
            self.assertIn("-oStrictHostKeyChecking=yes", run.call_args.args[0])
            with self.assertRaises(ValueError):
                VM["dispatch"]("-oBad", None, self.req)

    def test_unknown_publish_result_and_moved_head_stop(self):
        gate = Mock()
        gate.resolve_candidate.return_value = self.c
        gate.publish.side_effect = TimeoutError
        with tempfile.TemporaryDirectory() as d:
            args = (gate, Path(d), 1, self.c, "success", "run")
            with self.assertRaises(TimeoutError):
                VM["publish_once"](*args)
            with self.assertRaises(FileExistsError):
                VM["publish_once"](*args)
            gate.resolve_candidate.return_value = None
            with self.assertRaises(ValueError):
                VM["publish_once"](*args)
            gate.publish.assert_called_once()

    def test_confirmed_failure_can_be_superseded_by_new_success(self):
        gate = Mock()
        gate.resolve_candidate.return_value = self.c
        with tempfile.TemporaryDirectory() as d:
            args = (gate, Path(d), 1, self.c)
            VM["publish_once"](*args, "failure", "old")
            with self.assertRaises(FileExistsError):
                VM["publish_once"](*args, "success", "old")
            VM["publish_once"](*args, "success", "retry")
            with self.assertRaises(FileExistsError):
                VM["publish_once"](*args, "success", "retry")
            self.assertEqual(gate.publish.call_count, 2)

    def test_resume_only_same_due_quota_run(self):
        gate = Mock()
        paused = dict(state="PAUSED_QUOTA", run_id="r", current_sha=self.c.merge,
                      base_sha=self.c.base, repo_root="/checkout", resume_after=200)
        args = (gate, ROOT, ROOT, Path("/checkout"), self.c)
        gate.run_review.return_value = (10, paused)
        gate.run_runner.return_value = (0, self.result)
        with patch("time.time", return_value=199):
            self.assertEqual(VM["review_or_resume"](*args), (10, paused))
        gate.run_runner.assert_not_called()
        with patch("time.time", return_value=200):
            with patch.dict(paused, repo_root="/other"), self.assertRaises(ValueError):
                VM["review_or_resume"](*args)
            self.assertEqual(VM["review_or_resume"](*args), (0, self.result))
        gate.run_runner.assert_called_once_with(ROOT, ROOT, ["resume", "--run-id", "r"])

    def test_vm_waits_for_runner_to_commit_outcome_with_transport_keepalive(self):
        import os
        with patch.dict(os.environ, OMB_VM_CAPACITY="1"), \
                patch.dict(GATE.run_runner.__globals__) as namespace:
            namespace["command"] = Mock(return_value=Mock(stdout="{}", returncode=0))
            GATE.run_runner(ROOT, ROOT, ["status", "--run-id", "r"])
            self.assertIsNone(namespace["command"].call_args.kwargs["timeout"])
        with patch("subprocess.run", return_value=Mock(stdout="{}")) as ssh:
            VM["dispatch"]("trusted", None, self.req)
            self.assertIsNone(ssh.call_args.kwargs.get("timeout"))
            self.assertIn("-oServerAliveInterval=30", ssh.call_args.args[0])

    def test_merge_rechecks_both_statuses_and_current_main(self):
        gate = Mock(CONTEXT=GATE.CONTEXT, REPOSITORY=GATE.REPOSITORY, PULL_ENDPOINT=GATE.PULL_ENDPOINT)
        gate.publish_merge.side_effect = lambda n, c, validate, send: (validate(), send())[1]
        ok = {"statuses": [{"context": GATE.CONTEXT, "state": "success",
                            "target_url": f"https://github.com/{GATE.REPOSITORY}/pull/1"}]}
        gate.resolve_candidate.return_value = self.c
        with tempfile.TemporaryDirectory() as d:
            args = (gate, Path(d), 1, self.c, "success", "run")
            gate.github.side_effect = [ok, {"statuses": []}]
            with self.assertRaises(ValueError):
                VM["publish_once"](*args, merge=True)
            gate.github.side_effect = [ok, ok, STRICT, ENFORCED]
            gate.resolve_candidate.side_effect = [self.c, None]
            with self.assertRaises(ValueError):
                VM["publish_once"](*args, merge=True)
            gate.resolve_candidate.side_effect = None
            gate.github.side_effect = [ok, ok, STRICT, ENFORCED, {"merged": True, "sha": "f"*40}]
            with patch("builtins.print"):
                VM["publish_once"](*args, merge=True)
            gate.publish.assert_called_once()
            self.assertIn("sha=" + self.c.head, gate.github.call_args.args)
            self.assertIn("PUT", gate.github.call_args.args)
            gate.github.side_effect = [ok, ok, STRICT, ENFORCED]
            with self.assertRaises(FileExistsError):
                VM["publish_once"](*args, merge=True)

    def test_only_this_repository_accepts_the_exact_actions_rule(self):
        pub = GATE.pr_publication
        required = dict(context="unittest (ubuntu-latest)", integration_id=15368)
        for repository, check, strict, allow in [
            (GATE.REPOSITORY, required, True, True),
            ("other/project", required, True, False),
            (GATE.REPOSITORY, required, False, False),
            (GATE.REPOSITORY, dict(context=required["context"]), True, False),
            (GATE.REPOSITORY, dict(required, integration_id=23), True, False),
            (GATE.REPOSITORY, dict(required, context="unittest (macos-latest)"), True, False),
        ]:
            rule = dict(STRICT[0], parameters=dict(strict_required_status_checks_policy=strict,
                                                   required_status_checks=[check]))
            gate = Mock(CONTEXT=GATE.CONTEXT, REPOSITORY=repository)
            for entry in ("local", "vm"):
                gate.github.side_effect = [[rule], ENFORCED]
                with self.subTest(repo=repository, check=check, strict=strict, entry=entry):
                    def validate():
                        if entry == "local":
                            pub.require_strict_main(repository, gate.github)
                        else:
                            VM["require_strict_main"](gate)
                    if allow:
                        validate()
                    else:
                        with self.assertRaises((GATE.pr_ownership.OwnershipError, ValueError)):
                            validate()

    def test_server_must_enforce_current_main_without_bypass(self):
        gate = Mock(CONTEXT=GATE.CONTEXT, REPOSITORY=GATE.REPOSITORY)
        for rules, detail in [
            ([], ENFORCED),
            ([dict(STRICT[0], parameters={})], ENFORCED),
            (STRICT, dict(ENFORCED, enforcement="evaluate")),
            (STRICT, dict(ENFORCED, bypass_actors=[{"actor_id": 1}])),
            (STRICT, {}),
        ]:
            gate.github.side_effect = [rules, detail]
            with self.assertRaises(ValueError):
                VM["require_strict_main"](gate)

    def test_merge_lost_response_stops_reissue(self):
        gate = Mock(CONTEXT=GATE.CONTEXT, REPOSITORY=GATE.REPOSITORY, PULL_ENDPOINT=GATE.PULL_ENDPOINT)
        gate.publish_merge.side_effect = lambda n, c, validate, send: (validate(), send())[1]
        ok = {"statuses": [{"context": GATE.CONTEXT, "state": "success",
                            "target_url": f"https://github.com/{GATE.REPOSITORY}/pull/1"}]}
        gate.resolve_candidate.return_value = self.c
        gate.github.side_effect = [ok, ok, STRICT, ENFORCED, TimeoutError, ok, ok, STRICT, ENFORCED]
        with tempfile.TemporaryDirectory() as d:
            args = (gate, Path(d), 1, self.c, "success", "r")
            with self.assertRaises(TimeoutError):
                VM["publish_once"](*args, merge=True)
            with self.assertRaises(FileExistsError):
                VM["publish_once"](*args, merge=True)
            self.assertEqual(sum("PUT" in c.args for c in gate.github.call_args_list), 1)


class CodingDispatch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.task = dict(task_id="t", write_paths=["runner/src/example.py"])
        self.plan = dict(plan_id="plan", tasks=[self.task], project_root=str(self.root))
        self.req = dict(plan=self.plan, task="t", base="a"*40, authorize=True)
        self.args = Mock(plan=str(self.root / "p.json"), task_id="t", authorize=False,
                         local=False, live_selector=False, host="vm", ssh_config=None)
        self.gate = Mock(REPOSITORY=GATE.REPOSITORY)
        self.send = Mock()
        self.enterContext(patch.dict(VM["schedule"].__globals__, {
            "dispatch": self.send, "publisher": lambda runtime: self.gate,
        }))
        self.enterContext(patch("platform.system", return_value="Linux"))
        self.enterContext(patch("platform.machine", return_value="x86_64"))

    def schedule(self):
        Path(self.args.plan).write_text(json.dumps(self.plan))
        with patch("builtins.print"):
            return VM["schedule"](self.root, self.gate, self.args)

    def test_preview_local_only_and_dirty_tree(self):
        self.assertEqual(self.schedule(), 11)
        self.send.assert_not_called()
        self.args.authorize = True
        with patch("subprocess.call", return_value=11) as start:
            for item in ["GUI", "macOS", "xcodebuild", "osascript"]:
                with patch.dict(self.task, verification=[item]):
                    self.assertEqual(self.schedule(), 11)
                    self.assertEqual(start.call_args.args[0][:2], ["omb-runner", "start"])
                    with self.assertRaises(ValueError):
                        VM["start_remote"](self.root, self.req)
        self.gate.git.side_effect = ["a"*40, VM["ORIGIN"], " M x"]
        with self.assertRaises(ValueError):
            self.schedule()
        self.send.assert_not_called()

    def test_only_authorized_clean_matching_main_dispatched(self):
        self.args.authorize = True
        self.gate.git.side_effect = ["a"*40, VM["ORIGIN"], "", "a"*40, ""]
        receipt = dict(state="PAUSED_QUOTA", run_id=VM["coding_id"](self.plan, "t"), task_id="t",
                       base_sha="a"*40)
        self.send.return_value = {"result": receipt, "exit_code": 10}
        self.assertEqual(self.schedule(), 10)
        self.send.assert_called_once_with("vm", None, dict(self.req, live_selector=False))

    def test_stale_coding_receipt_rejected(self):
        self.args.authorize = True
        valid = dict(base_sha="a"*40, state="DONE", task_id="t", run_id=VM["coding_id"](self.plan, "t"))

        def dispatch(**changes):
            self.gate.git.side_effect = ["a"*40, VM["ORIGIN"], "", "a"*40, ""]
            self.send.return_value = {"result": dict(valid, **changes), "exit_code": 0}
            return self.schedule()

        self.assertEqual(dispatch(), 0)
        for key, value in (("base_sha", "b"*40), ("task_id", "other-task"), ("run_id", "other-run")):
            with self.subTest(field=key), self.assertRaisesRegex(ValueError, "unexpected coding receipt"):
                dispatch(**{key: value})

    def prepare_local_runtime(self):
        job = self.root / VM["coding_id"](self.plan, "t")
        runtime = job / "trusted"
        runtime.mkdir(parents=True)
        GATE.git(runtime, "init", "-q", "-b", "main")
        GATE.git(runtime, "-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                 "commit", "-qm", "base", "--allow-empty")
        self.req["base"] = GATE.git(runtime, "rev-parse", "HEAD")
        self.gate.git.side_effect = GATE.git
        status = dict(run_id=job.name, task_id="t", base_sha=self.req["base"], state="PAUSED_APPROVAL",
                      repo_root=str(job / "checkout"))
        self.gate.run_runner.side_effect = lambda _, root, argv: (11 if argv[0] == "start" else 0, status)
        return job

    def test_interruption_before_coding_can_retry_setup_only(self):
        job = self.prepare_local_runtime()

        def fail_setting_origin(repo, *args):
            if args[:2] == ("remote", "set-url"):
                raise TimeoutError("interrupted after clone")
            return GATE.git(repo, *args)

        self.gate.git.side_effect = fail_setting_origin
        with self.assertRaises(TimeoutError):
            VM["start_remote"](self.root, self.req)
        self.assertFalse((job / "issued").exists())
        self.gate.run_runner.assert_not_called()
        self.gate.git.side_effect = GATE.git
        for _ in range(2):
            self.assertEqual(VM["start_remote"](self.root, self.req)["exit_code"], 11)
        self.assertEqual(GATE.git(job / "checkout", "remote", "get-url", "origin"), VM["ORIGIN"])
        self.assertEqual([call.args[2][0] for call in self.gate.run_runner.call_args_list], ["start", "status"])

    def test_unissued_checkout_preserves_work_and_only_reuses_the_approved_base(self):
        job = self.prepare_local_runtime()
        checkout = job / "checkout"
        GATE.git(job, "clone", "--quiet", "--no-local", str(job / "trusted"), str(checkout))
        note = checkout / "unsaved.txt"
        note.write_text("pending work")
        with self.assertRaisesRegex(ValueError, "checkout changed"):
            VM["start_remote"](self.root, self.req)
        self.assertEqual(note.read_text(), "pending work")
        self.gate.run_runner.assert_not_called()
        note.unlink()
        self.assertEqual(VM["start_remote"](self.root, self.req)["exit_code"], 11)
        self.gate.run_runner.assert_called_once()

    def test_disconnected_writer_reuses_status_not_start(self):
        with patch.dict(self.req, authorize=False), self.assertRaises(ValueError):
            VM["start_remote"](self.root, self.req)
        def runtime(job, base):
            job.mkdir(exist_ok=True)
            return job / "trusted"
        def git(repo, *args):
            if args[0] == "clone":
                Path(args[-1]).mkdir()
        self.gate.git.side_effect = git
        results = {}
        def run(trusted, root, argv):
            if argv[0] == "start":
                results.update(run_id=argv[argv.index("--run-id")+1], state="PAUSED_APPROVAL",
                               repo_root=argv[argv.index("--repo")+1], task_id="t", base_sha="a"*40)
                raise TimeoutError
            if argv[0] == "resume":
                return 10, results
            return 0, results
        self.gate.run_runner.side_effect = run
        with patch.dict(VM["start_remote"].__globals__, trusted_runtime=runtime):
            with self.assertRaises(TimeoutError):
                VM["start_remote"](self.root, self.req)
            self.assertEqual(VM["start_remote"](self.root, self.req)["exit_code"], 11)
            with patch.dict(self.req, base="e"*40), self.assertRaises(ValueError):
                VM["start_remote"](self.root, self.req)
            results.update(state="PAUSED_QUOTA", resume_after=1, current_sha="a"*40)
            self.gate.git.side_effect = ["a"*40, ""]
            VM["start_remote"](self.root, self.req)
            self.assertEqual([m.args[2][0] for m in self.gate.run_runner.call_args_list],
                             ["start", "status", "status", "resume"])

    def test_coding_receipt_rejects_changed_checkout(self):
        for head, dirty in [("b"*40, ""), ("a"*40, " M file")]:
            self.gate.git.side_effect = [head, dirty]
            with self.assertRaises(ValueError):
                VM["check_saved_checkout"](self.gate, self.root, {"current_sha": "a"*40})
