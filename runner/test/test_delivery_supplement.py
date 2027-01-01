"""An isolated toy PR, two local commits, real ownership/approval/leases. No cloud or Docker required."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from omb_runner import (comparison_purpose as cp, deliver, delivery_prepush as pre,
                        delivery_probe as probe, delivery_supplement as sup, pr_ownership as po, store)
from omb_runner.config import RunnerConfig
import test_deliver_loop as fixtures


class PurposeTests(unittest.TestCase):
    def test_registered_matrix_and_image_argument_positions(self):
        cases = probe.cases(extended=True)["cases"]
        self.assertEqual(len(cases), 31)
        self.assertEqual([c["case"] for c in cases if c["expected"]],
                         ["direct", "relative", "stdin", "named-v1", "named-v2", "short-v1", "short-v2",
                          "long-v1", "long-v2", "compat-positive-v1"])
        for case in cases[3:7]:
            with self.subTest(case=case["case"]), self.assertRaises(ValueError):
                cp.purpose(case["commands"][1], probe.IMAGE, probe.SCRIPT)
        for flag in ("--label", "--env", "--workdir", "--pull", "--unknown", "--entrypoint"):
            cmd = f"docker run {flag} {probe.IMAGE} other python3 {probe.SCRIPT}"
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                cp.purpose(cmd, probe.IMAGE, probe.SCRIPT)
        for token in ("-c print()", "-m tool", "-m py_compile", "other.py", "--bad", "x && python3"):
            with self.subTest(token=token), self.assertRaises(ValueError):
                cp.purpose(f"docker run {probe.IMAGE} python3 {token} {probe.SCRIPT}", probe.IMAGE, probe.SCRIPT)

    def test_controller_contract_legacy_compatibility_and_exact_roles(self):
        start = ('docker run --rm --init --pull never --network none --read-only --cap-drop ALL '
                 '--security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m '
                 '--mount "type=bind,src=$PWD,dst=/candidate,readonly" -w /candidate/runner -e HOME=/tmp ')
        script = "runner/scripts/assessment_unittest.py"
        commands = [start + "--label omb-runner.unittest=experiments -e PYTHONPATH=src:test "
                    "-e PYTHONDONTWRITEBYTECODE=1 "+probe.RUNTIME+" python3 -B -m unittest discover "
                    "-s test -p 'test_experiment*.py' -v",
                    'git --no-replace-objects cat-file blob "\x24{OMB_DIFF_BASE}:' + script + '" | ' + start
                    + "-i --label omb-runner.unittest=assessment " + probe.RUNTIME + " python3 -I -B -"]
        roles = {"experiments": "unittest", "assessment": "git-stdin"}
        controls = [dict(name=n, command_sha256=sha256(c.encode()).hexdigest()) for n,c in zip(roles, commands)]
        self.assertEqual([s["command_sha256"] for s in controls], [
            "b7674d52d5f86d14e438d6f79f504aec94b08ee6364fe03a76c094329e99000b",
            "d0588e29ef1638778b2e2fa1ee9b9270ffba60418e8664befbcdafd6ce1ce551"])
        doc = dict(version=1, script=script, image=probe.RUNTIME, controls=controls)
        self.assertEqual(cp.bind(doc, commands), roles)
        doc["version"] = 2
        with self.assertRaises(ValueError):
            cp.bind(doc, commands)
        for spec in controls:
            spec["purpose"] = roles[spec["name"]]
        self.assertEqual(cp.bind(doc, commands), roles)
        with self.assertRaises(ValueError):
            cp.bind(doc, commands[::-1])
        controls[0]["purpose"] = "git-stdin"
        with self.assertRaises(ValueError):
            cp.bind(doc, commands)

    def test_bound_roles_survive_preview_resume_and_receipt_only_for_the_same_packet(self):
        from omb_runner import merge_contract
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        head = "3"*40
        checkout = tmp/"checkout"
        root = tmp/"outside"
        root.mkdir(mode=0o700)
        commands = next(c["commands"] for c in probe.cases(extended=True)["cases"] if c["case"] == "named-v2")
        roles = {"experiments": "unittest", "assessment": "git-stdin"}
        specs = [dict(name=n, purpose=roles[n], command_sha256=sha256(c.encode()).hexdigest())
                 for n, c in zip(roles, commands)]
        contract = dict(version=2, base_sha="a"*40, image=probe.IMAGE, script=probe.SCRIPT, controls=specs)
        pin = merge_contract.digest(contract)
        raw = json.dumps(dict(contract=contract, head_sha=head)).encode()
        path = root/(head+".json")
        path.write_bytes(raw)
        path.chmod(0o600)
        summary = dict(controls=specs, packet_sha256=sha256(raw).hexdigest(), packet=str(path), contract_sha256=pin)
        result = dict(gate_summary=dict(checks=dict(merge_comparison=summary)))
        preview = dict(merge_candidate=dict(base_sha="a"*40, comparison_sha256=merge_contract.digest(summary)))
        ctx = dict(deliver_candidate_worktree=checkout, deliver_current_head_sha=head, deliver_objects_dir=tmp)
        self.enterContext(patch.dict(os.environ, OMB_MERGE_COMPARISON=json.dumps(
            {str(checkout): dict(directory=str(root), contract_sha256=pin)})))
        policy = dict(verification_policy=dict(stages=dict(merge=dict(rules=[dict(test_commands=commands)]))))
        self.enterContext(patch("omb_runner.merge_comparison._regular_blob", return_value=json.dumps(policy).encode()))
        bound = cp.observe(ctx, preview)
        self.assertEqual(bound["purposes"], roles)
        self.assertEqual(cp.observe(ctx, preview, result=result), bound)
        for location, recorded in (
            ("test_commands", [f"  {c}  " for c in commands]),
            ("documentation_test_commands", commands),
        ):
            variant = dict(verification_policy=dict(stages=dict(merge={location: recorded})))
            with self.subTest(location=location), patch(
                "omb_runner.merge_comparison._regular_blob", return_value=json.dumps(variant).encode()
            ):
                self.assertEqual(cp.observe(ctx, preview, result=result), bound)
        with patch.dict(os.environ, OMB_MERGE_COMPARISON="{}"), self.assertRaises(merge_contract.Recheck):
            cp.observe(ctx, preview)
        other = deepcopy(result)
        other["gate_summary"]["checks"]["merge_comparison"]["controls"][1]["purpose"] = "unittest"
        with self.assertRaises(merge_contract.Recheck):
            cp.observe(ctx, preview, result=other)
        path.write_bytes(raw+b" ")
        with self.assertRaises(merge_contract.Recheck):
            cp.observe(ctx, preview, result=result)
        path.unlink()
        path.symlink_to(path)
        with self.assertRaises(merge_contract.Recheck):
            cp.observe(ctx, preview)

    def test_purpose_recognizes_the_same_python_options_on_preview_and_receipt(self):
        from omb_runner import merge_comparison
        for flags in ("-u -B", "-E -s", "-I -P", "-q -B"):
            command = f"docker run {probe.IMAGE} python3 {flags} -m unittest discover"
            with self.subTest(flags=flags):
                self.assertEqual(merge_comparison._classify_command_purpose(
                    command, probe.IMAGE, probe.SCRIPT), "unittest")
                self.assertEqual(cp.purpose(command, probe.IMAGE, probe.SCRIPT), "unittest")

    def test_controls_share_docker_options_and_keep_the_image_position(self):
        from omb_runner import merge_comparison
        for option in ("-l omb-runner.unittest=experiments", "--label=probe", "--network=none --pull=never"):
            prefix = f"docker run {option} {probe.IMAGE} python3 -u "
            for target, role in (("-m unittest", "unittest"), (probe.SCRIPT, "script")):
                command = prefix + target
                with self.subTest(command=command):
                    self.assertEqual(merge_comparison._classify_command_purpose(
                        command, probe.IMAGE, probe.SCRIPT), role)
                    self.assertEqual(cp.purpose(command, probe.IMAGE, probe.SCRIPT), role)
        for option in ("-l", "--label=", "--unknown=value", "--init=yes", "--network --rm"):
            with self.subTest(option=option), self.assertRaises(ValueError):
                cp.purpose(f"docker run {option} {probe.IMAGE} python3 -m unittest", probe.IMAGE, probe.SCRIPT)

    def test_unrelated_or_partial_output_is_never_decisive(self):
        spec = probe.cases(extended=False)
        target = {"after": "local"}
        packet = dict(target=target, spec=spec, results=[], probe=probe._identity(), disagreements=[])
        with self.assertRaises(ValueError):
            probe.validate(packet, target, extended=False)
        for case in spec["cases"]:
            yes = case["expected"]
            packet["results"].append(dict(case=case["case"], bound=yes, preview=0 if yes else 2, executed=False,
                                          reason=None if yes else "invalid_merge_comparison"))
        self.assertEqual(probe.validate(packet, target, extended=False), [])
        for field, value in (("executed", True), ("bound", 1), ("preview", 1), ("reason", "unrelated")):
            changed = deepcopy(packet)
            changed["results"][0][field] = value
            with self.assertRaises(ValueError):
                probe.validate(changed, target, extended=False)
        with self.assertRaises(ValueError):
            probe.validate(packet, dict(after="other"), extended=False)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DeliverLoopTests()
        self.fixture.setUp()
        fixtures.install_test_reviewer(self.fixture)
        self.addCleanup(self.fixture.doCleanups)
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db = self.tmp/"state/runner.sqlite3"
        self.cfg = RunnerConfig.from_env(db_path=self.db, state_dir=self.db.parent)
        self.scope = po.Scope(777, 14)
        self.session = "isolated-controller"
        self.parent = "stopped-local"
        self.child = "next-local"
        self.gh = fixtures.FakeGitHubFixture(self.tmp)
        self.head = self.gh.head_sha()
        self.mode = self.tmp/"mode"
        self.mode.write_text(json.dumps(dict(fail_until_fixed=True)))
        self.mock_body = fixtures._mock_codex_script(self.mode, self.tmp/"model-record")
        model = fixtures._write_exec(self.tmp/"model", self.mock_body.replace("return 42", "return 41"))
        self.enterContext(patch.dict(os.environ, OMB_CODEX_BIN=model))
        self.enterContext(patch.object(deliver, "github_api", side_effect=self.gh.fake_github_api))
        self.enterContext(patch.object(probe, "_files"))
        self.enterContext(patch.object(probe.transport, "measure", side_effect=probe.transport.expected))
        self.enterContext(patch.object(probe, "_execute", side_effect=self.preview))
        self.actions = []
        self.corrupt = None
        self.unresolved = False
        consent = po.Owner._consent

        def respond(owner, op):
            self.assertEqual(owner.scope, self.scope)
            self.assertEqual(po.root(), self.fixture.owner_dir)
            self.actions.append(op)
            def acknowledge():
                for _ in range(300):
                    snapshot = self.scope.inspect()
                    if snapshot.get("request") == op:
                        self.scope.control("ack", generation=owner.generation, session=self.session,
                                           request_id=op["id"])
                        return
                    time.sleep(.01)
                self.scope.control("stop", generation=owner.generation)
                raise AssertionError("missing fixture request")
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(acknowledge)
                consent(owner, op)
                future.result()
            if self.corrupt:
                self.corrupt(op)
        self.enterContext(patch.object(po.Owner, "_consent", respond))

    def preview(self, directory):
        spec = json.loads((directory/"cases.json").read_text())
        old = len(spec["cases"]) == 7
        def outcome(case):
            yes = case["case"] in {"direct", "relative", "stdin", "named-v1", "named-v2",
                                    "short-v1", "short-v2", "long-v1", "long-v2", "compat-positive-v1"}
            if not old and getattr(self, "pending_continuation", False) and case["case"] in probe.CONTINUATION_DEFECTS:
                yes = True
            if (old or self.unresolved) and case["case"] in probe.EXPECTED_DEFECTS:
                yes = True
            return dict(case=case["case"], bound=yes, preview=0 if yes else 2, executed=False,
                        reason=None if yes else "invalid_merge_comparison")
        return [outcome(c) for c in spec["cases"]]

    def call(self, command, run, *opts, rc=0):
        code, value = self.fixture._run_cli(["--db", str(self.db), "--state-dir", str(self.db.parent), command,
                                             "--run-id", run, "--owner-session", self.session, *opts])
        self.assertEqual(code, rc, value)
        return value

    def row(self, name):
        with closing(store.connect(self.db)) as conn:
            return store.load_run(conn, name)

    def snapshot(self):
        with po._transaction() as db:
            owner = po._read(db, self.scope.key)
            return sup._budget(db, self.scope, owner["run_key"])

    def start(self):
        cat, readiness = fixtures._write_catalog(self.tmp/"catalog.json")
        def interrupt(config, run, decision, attempt):
            self.before = decision
            self.scope.control("stop", generation=1)
            po.current().check()
        with patch.object(pre, "check", side_effect=interrupt):
            self.call("deliver", self.parent, "--pr", "14", "--github-repo", self.gh.repository,
                      "--origin-url", str(self.gh.bare), "--catalog", str(cat), "--readiness", str(readiness),
                      "--max-retries", "1", "--authorize", "--no-publish-status", rc=2)
        self.original = self.row(self.parent)
        self.assertEqual(self.original["state"], "DELIVER_PREPUSH")
        self.assertEqual(self.scope.inspect()["state"], "stopped")
        self.s0 = self.snapshot()
        self.assertEqual(self.s0.pr_remaining, 0)
        target = self.before["target"]
        self.pins = ["--pr", "14", "--repo-id", "777", "--takeover", "1", "--expected-base", target["base"],
                     "--expected-head", self.head, "--expected-proposal", target["after"],
                     "--expected-tree", target["tree"], "--expected-candidate",
                     self.original["context"]["merge_candidate"]["candidate_sha"],
                     "--expected-plan-sha256", self.before["plan_sha256"], "--expected-pr-version", str(self.s0.pr_version)]
        self.tree = Path(self.original["repo_root"])
        fixtures._write_exec(self.tmp/"model", self.mock_body)
        self.actions.clear()

    def hold(self):
        first = self.call("hold-prepush", self.parent, *self.pins)
        self.assertFalse(first["recorded"])
        self.evidence = first["evidence_sha256"]
        self.pinned = [*self.pins, "--expected-evidence-sha256", self.evidence]
        self.assertTrue(self.call("hold-prepush", self.parent, *self.pinned)["recorded"])
        self.assertEqual(self.snapshot(), self.s0)
        self.approval = [*self.pinned, "--successor", self.child, "--change-id", "one-extra", "--authorize",
                         "--note", "preserve previous local commit"]

    def ready(self):
        self.start()
        self.hold()
        parked = self.call("adopt-prepush", self.parent, *self.approval)
        self.assertEqual(parked["owner_state"], "paused")
        self.assertEqual(self.snapshot().run_remaining, 1)
        self.assertEqual(self.gh.head_sha(), self.head)

    def test_handoff_runs_normal_selection_one_repair_and_cumulative_checks(self):
        self.ready()
        self.assertEqual(self.actions, [])
        done = self.call("resume", self.child)
        self.assertEqual(done["state"], "DONE")
        self.assertEqual([r["action"] for r in self.actions], ["repair", "push"])
        self.assertTrue(all(r["detail"]["supplement_sha256"] == self.evidence for r in self.actions))
        self.assertEqual(fixtures._git(self.gh.bare, "rev-parse", self.gh.head_sha()+"^"), self.original["current_sha"])
        self.assertEqual(self.snapshot().pr_remaining, 0)
        self.assertEqual(self.snapshot().run_remaining, 0)
        self.assertEqual(self.row(self.parent), self.original)
        self.assertNotIn("prepush_hold", self.scope.inspect())
        self.assertEqual(self.row(self.child)["retry_count"], 1)
        self.assertEqual(self.gh.statuses, [])

    def test_reject_wrong_inputs_and_deny_normal_takeover(self):
        self.start()
        for opt in ("--expected-base", "--expected-candidate", "--expected-proposal", "--expected-tree",
                    "--expected-plan-sha256", "--expected-pr-version", "--expected-head", "--pr", "--repo-id",
                    "--takeover"):
            args = list(self.pins)
            i = args.index(opt) + 1
            args[i] = "99" if opt in ("--pr", "--repo-id", "--takeover", "--expected-pr-version") else "0"*len(args[i])
            with self.subTest(flag=opt):
                self.call("hold-prepush", self.parent, *args, rc=2)
        self.call("hold-prepush", self.parent, *self.pins, "--expected-evidence-sha256", "0"*64, rc=2)
        self.assertNotIn("prepush_hold", self.scope.inspect())
        dirty = self.tree/"unreviewed"
        dirty.write_text("changed")
        self.call("hold-prepush", self.parent, *self.pins, rc=2)
        dirty.unlink()
        self.hold()
        self.call("resume", self.parent, "--takeover", "1", rc=2)
        self.call("adopt-prepush", self.parent, *self.approval[:-1], "", rc=2)
        self.gh.advance_main()
        self.call("adopt-prepush", self.parent, *self.approval, rc=2)
        self.assertEqual(self.gh.head_sha(), self.head)
        self.assertEqual(self.s0, self.snapshot())
        self.assertEqual(self.actions, [])

    def test_interrupted_setup_only_same_grant_can_resume_without_double_amendment(self):
        self.start()
        self.hold()
        fund = sup._fund
        def fail_after_amendment(*args):
            fund(*args)
            raise InterruptedError("rehearse rollback")
        with patch.object(store, "create_run", side_effect=InterruptedError("before create")):
            self.call("adopt-prepush", self.parent, *self.approval, rc=2)
        self.assertEqual(self.scope.inspect()["prepush_hold"]["phase"], "preparing")
        with patch.object(sup, "_fund", side_effect=fail_after_amendment):
            self.call("adopt-prepush", self.parent, *self.approval, rc=2)
        self.assertEqual(self.s0, self.snapshot())
        self.call("adopt-prepush", self.parent, *self.approval[:-1], "other", rc=2)
        self.call("resume", self.parent, "--takeover", "1", rc=2)
        self.call("resume", self.child, "--takeover", "1", rc=2)
        self.call("adopt-prepush", self.parent, *self.approval)
        self.call("adopt-prepush", self.parent, *self.approval, rc=2)
        budget = self.snapshot()
        self.assertEqual((budget.pr_remaining, budget.run_remaining, budget.pr_version), (1, 1, self.s0.pr_version+1))
        self.assertEqual(budget.reservations, self.s0.reservations)
        self.assertEqual(len(budget.amendments), 1)
        self.assertEqual(self.row(self.parent), self.original)
        self.assertEqual(self.actions, [])

    def test_changed_finding_after_consent_rejects_without_charge(self):
        self.ready()
        def corrupt(op):
            self.assertEqual(op["action"], "repair")
            with po._transaction() as db:
                db.execute("UPDATE prepush_holds SET record='{}' WHERE scope=?", (self.scope.key,))
        self.corrupt = corrupt
        self.call("resume", self.child, rc=2)
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(self.snapshot().run_remaining, 1)
        self.assertEqual(self.row(self.child)["retry_count"], 0)
        self.assertEqual(self.gh.head_sha(), self.head)

    def test_unresolved_supplement_does_not_send_or_charge_again(self):
        self.ready()
        self.unresolved = True
        out = self.call("resume", self.child, rc=1)
        self.assertEqual(out["state"], "BLOCKED")
        self.assertEqual(self.gh.head_sha(), self.head)
        self.assertEqual([op["action"] for op in self.actions], ["repair"])
        self.assertEqual(self.snapshot().run_remaining, 0)
        row = self.row(self.child)
        self.assertEqual(row["context"]["prepush_receipt"]["failures"][0]["gate"], "prepush_supplement")

    def test_base_moves_after_push_consent(self):
        self.ready()
        def move(op):
            if op["action"] == "push":
                self.gh.advance_main()
        self.corrupt = move
        self.call("resume", self.child, rc=2)
        self.assertEqual([op["action"] for op in self.actions], ["repair", "push"])
        self.assertEqual(self.gh.head_sha(), self.head)
        self.assertEqual(self.snapshot().run_remaining, 0)
        self.assertFalse(self.scope.inspect()["pending"])

    def test_changed_probe_after_push_consent(self):
        self.ready()
        def corrupt(op):
            if op["action"] == "push":
                with closing(store.connect(self.db)) as conn:
                    ctx = store.load_run(conn, self.child)["context"]
                    ctx["prepush_receipt"]["supplement"]["results"][0]["bound"] = False
                    store.commit_step(conn, self.child, next_state="DELIVER_PREPUSH",
                                      reason="fixture_change", context=ctx)
        self.corrupt = corrupt
        self.call("resume", self.child, rc=1)
        self.assertEqual([op["action"] for op in self.actions], ["repair", "push"])
        self.assertEqual(self.gh.head_sha(), self.head)
        self.assertEqual(self.snapshot().run_remaining, 0)
        self.assertFalse(self.scope.inspect()["pending"])

    def test_incomplete_regression_rechecks_without_new_repair(self):
        self.ready()
        with patch.object(probe, "_execute", side_effect=ValueError("fixture unavailable")):
            paused = self.call("resume", self.child, rc=11)
        self.assertEqual(paused["pause_reason"], "prepush_checks_incomplete")
        self.assertEqual(self.gh.head_sha(), self.head)
        saved = self.snapshot()
        done = self.call("approve", self.child, "--run-now")
        self.assertEqual(done["state"], "DONE")
        self.assertEqual(saved, self.snapshot())
        self.assertEqual([op["action"] for op in self.actions], ["repair", "push"])

    def test_recomputed_by_other_reader_before_transmission(self):
        self.ready()
        verified = []
        def check(op):
            if op["action"] != "push":
                return
            row = self.row(self.child)
            with ThreadPoolExecutor(max_workers=1) as pool:
                def audit():
                    self.assertIsNone(po.current(required=False))
                    with closing(store.connect(self.db)) as audit_db:
                        return pre.plan(audit_db, self.cfg, row, row["context"])
                plan = pool.submit(audit).result()
            self.assertEqual(plan, row["context"]["prepush_receipt"]["decision"])
            verified.append(plan["supplement"]["proposal"])
        self.corrupt = check
        self.call("resume", self.child)
        self.assertEqual(verified, [self.original["current_sha"]])

    def test_extra_commit_cannot_be_sent(self):
        self._extra_commit(report_head=True)

    def test_unreported_commit_stops_before_prepush(self):
        self._extra_commit(report_head=False)
        self.assertEqual(self.row(self.child)["context"]["prepush_error"]["error"], "worker_commit_sha_mismatch")

    def _extra_commit(self, *, report_head):
        self.ready()
        finalize = deliver.finalize_and_push_fix

        def extra(conn, config, run, ctx):
            branch = Path(ctx["deliver_branch_worktree"])
            fixtures._git(branch, "commit", "--allow-empty", "-qm", "extra")
            if report_head:
                # Even a matching final SHA cannot authorize two repair commits.
                ctx["last_worker_result"]["commit_sha"] = fixtures._git(branch, "rev-parse", "HEAD")
            return finalize(conn, config, run, ctx)

        with patch.object(deliver, "finalize_and_push_fix", side_effect=extra):
            self.call("resume", self.child, rc=2 if report_head else 1)
        self.assertEqual([op["action"] for op in self.actions], ["repair"])
        self.assertEqual(self.gh.head_sha(), self.head)
        self.assertEqual(self.snapshot().run_remaining, 0)


    def stopped_successor(self):
        self.ready()
        fixtures._write_exec(self.tmp/"model", self.mock_body.replace("return 42", "return 40"))

        def stop(config, run, decision, attempt):
            self.prior_decision = decision
            self.scope.control("stop", generation=3)
            po.current().check()

        with patch.object(pre, "check", side_effect=stop):
            self.call("resume", self.child, rc=2)
        self.spent = self.row(self.child)
        self.assertEqual(self.spent["state"], "DELIVER_PREPUSH")
        self.assertEqual(self.actions[-1]["action"], "repair")
        self.actions.clear()
        self.last = self.snapshot()
        self.assertEqual((self.last.run_remaining, self.last.pr_remaining), (0, 0))
        self.assertEqual(len(self.last.reservations), 2)
        fixtures._write_exec(self.tmp/"model", self.mock_body)
        target = self.prior_decision["target"]
        self.next_run = "continuation"
        self.fixed = ["--pr", "14", "--repo-id", "777", "--takeover", "3", "--expected-base", target["base"],
                      "--expected-head", self.head, "--expected-proposal", target["after"],
                      "--expected-tree", target["tree"], "--expected-candidate",
                      self.original["context"]["merge_candidate"]["candidate_sha"],
                      "--expected-pr-version", str(self.last.pr_version)]
        with po._transaction() as db:
            self.prior = dict(po._hold(db, self.scope.key))
        inspected = self.call("inspect-prepush", self.child, *self.fixed)
        self.assertEqual(inspected["pins"]["prior_sha256"], sup.digest(self.prior))
        self.assertEqual(inspected["pins"]["plan_sha256"], self.prior_decision["plan_sha256"])
        self.assertFalse(inspected["recorded"])
        self.more = [*self.fixed, "--expected-plan-sha256", self.prior_decision["plan_sha256"],
                     "--expected-prior-sha256", sup.digest(self.prior)]
        self.pending_continuation = True

    def prepare_continuation(self):
        self.stopped_successor()
        preview = self.call("hold-prepush", self.child, *self.more)
        self.assertFalse(preview["recorded"])
        self.assertEqual(preview["finding"]["report"]["disagreements"], probe.CONTINUATION_DEFECTS)
        self.second = [*self.more, "--expected-evidence-sha256", preview["evidence_sha256"]]
        self.again = [*self.second, "--successor", self.next_run, "--change-id", "consent-two",
                      "--authorize", "--note", "only the last proposal"]
        self.assertEqual(self.snapshot(), self.last)

    def rotate(self):
        self.prepare_continuation()
        self.assertTrue(self.call("hold-prepush", self.child, *self.second)["recorded"])
        self.pending_continuation = False
        self.assertEqual(self.snapshot(), self.last)
        self.assertEqual(self.scope.inspect()["prepush_hold"]["phase"], "held")
        self.assertEqual(self.row(self.child), self.spent)

    def test_continue_only_last_proposal_then_verify_three_commit_push(self):
        self.rotate()
        parked = self.call("adopt-prepush", self.child, *self.again)
        self.assertEqual(parked["generation"], 4)
        self.assertEqual(self.snapshot().reservations, self.last.reservations)
        done = self.call("resume", self.next_run)
        self.assertEqual(done["state"], "DONE")
        self.assertEqual([r["action"] for r in self.actions], ["repair", "push"])
        for r in self.actions:
            self.assertEqual(r["detail"]["proposal"], self.spent["current_sha"])
            self.assertEqual(r["detail"]["supplement_sha256"], self.second[-1])
        head = self.gh.head_sha()
        self.assertEqual(fixtures._git(self.gh.bare, "rev-parse", head+"^"), self.spent["current_sha"])
        self.assertEqual(fixtures._git(self.gh.bare, "rev-parse", head+"^^"), self.original["current_sha"])
        self.assertEqual(fixtures._git(self.gh.bare, "rev-parse", head+"^^^"), self.head)
        self.assertEqual(self.row(self.child), self.spent)
        self.assertEqual(self.row(self.parent), self.original)
        self.assertNotIn("prepush_hold", self.scope.inspect())
        self.assertEqual(self.snapshot().pr_remaining, 0)
        self.assertEqual(len(self.snapshot().reservations), 3)
        self.assertEqual(len(self.snapshot().amendments), 2)
        with po._transaction() as db:
            snapshot = db.execute("SELECT snapshot FROM prepush_predecessors WHERE scope=?", (self.scope.key,)).fetchone()
            self.assertEqual(json.loads(snapshot[0]), self.prior)
            for key in ("source_key", "child_key"):
                with self.assertRaises(po.OwnershipError):
                    po._guard_transfer(db, self.scope.key, self.prior[key], attached=True)

    def test_no_rotation_for_unpinned_stale_or_unverified_findings(self):
        self.stopped_successor()
        self.call("hold-prepush", self.child, *self.more[:-2], rc=2)
        self.call("hold-prepush", self.child, *self.more[:-1], "0"*64, rc=2)
        self.call("hold-prepush", self.child, *self.more, "--expected-evidence-sha256", "0"*64, rc=2)
        self.pending_continuation = False
        self.call("hold-prepush", self.child, *self.more, rc=2)
        self.pending_continuation = True
        with patch.object(probe.transport, "measure", side_effect=ValueError("no transport")):
            self.call("hold-prepush", self.child, *self.more, rc=2)
        with patch.object(probe.transport, "measure", return_value=[]):
            self.call("hold-prepush", self.child, *self.more, rc=2)
        self.gh.advance_main()
        self.call("hold-prepush", self.child, *self.more, rc=2)
        self.assertEqual(self.snapshot(), self.last)
        with po._transaction() as db:
            self.assertEqual(dict(po._hold(db, self.scope.key)), self.prior)
            self.assertFalse(db.execute("SELECT 1 FROM prepush_predecessors").fetchone())
        self.assertEqual(self.actions, [])

    def test_rotation_and_creation_failures_preserve_exactly_one_grant(self):
        self.prepare_continuation()
        rotate = sup.lineage.rotate

        def interrupt(*args):
            rotate(*args)
            raise InterruptedError("interrupt rotation")

        with patch.object(sup.lineage, "rotate", side_effect=interrupt):
            self.call("hold-prepush", self.child, *self.second, rc=2)
        with po._transaction() as db:
            self.assertEqual(dict(po._hold(db, self.scope.key)), self.prior)
            self.assertFalse(db.execute("SELECT 1 FROM prepush_predecessors").fetchone())
        self.call("hold-prepush", self.child, *self.second)
        self.call("hold-prepush", self.child, *self.second, rc=2)
        self.call("resume", self.child, "--takeover", "3", rc=2)
        self.call("adopt-prepush", self.parent, *self.approval, rc=2)
        with patch.object(store, "create_run", side_effect=InterruptedError("interrupt setup")):
            self.call("adopt-prepush", self.child, *self.again, rc=2)
        self.call("adopt-prepush", self.child, *self.again[:-1], "different", rc=2)
        self.assertEqual(self.snapshot(), self.last)
        self.call("adopt-prepush", self.child, *self.again)
        self.call("adopt-prepush", self.child, *self.again, rc=2)
        self.assertEqual(self.snapshot().reservations, self.last.reservations)
        self.assertEqual(self.snapshot().pr_remaining, 1)
        self.assertEqual(self.actions, [])

    def test_archive_changed_after_approval_blocks_without_spend(self):
        self.rotate()
        self.call("adopt-prepush", self.child, *self.again)

        def corrupt(op):
            with po._transaction() as db:
                changed = dict(self.prior, proof="unrelated")
                db.execute("UPDATE prepush_predecessors SET snapshot=? WHERE scope=?",
                           (po._encode(changed), self.scope.key))

        self.corrupt = corrupt
        self.call("resume", self.next_run, rc=2)
        self.assertEqual([o["action"] for o in self.actions], ["repair"])
        self.assertEqual(self.snapshot().reservations, self.last.reservations)
        self.assertEqual(self.snapshot().pr_remaining, 1)
        self.assertEqual(self.gh.head_sha(), self.head)

    def test_competing_controller_and_changed_reservation_cannot_rotate(self):
        self.prepare_continuation()
        with ThreadPoolExecutor(max_workers=1) as pool, po._driver(self.scope.key):
            task = pool.submit(self.call, "hold-prepush", self.child, *self.second, rc=2)
            task.result(timeout=10)
        self.assertEqual(self.snapshot(), self.last)
        with po._transaction() as db:
            db.execute("UPDATE review_budget_reservations SET policy_id=? WHERE run_id=?",
                       ("different", self.prior["child_key"]))
        self.call("hold-prepush", self.child, *self.second, rc=2)
        self.assertEqual(self.actions, [])
        with po._transaction() as db:
            self.assertEqual(dict(po._hold(db, self.scope.key)), self.prior)

    def test_receipt_marker_corruption_during_consent_blocks_push(self):
        self.rotate()
        self.call("adopt-prepush", self.child, *self.again)

        def corrupt(op):
            if op["action"] == "push":
                with closing(store.connect(self.db)) as conn:
                    ctx = store.load_run(conn, self.next_run)["context"]
                    ctx["prepush_receipt"]["supplement"]["transport"][0]["exit_code"] = 23
                    store.commit_step(conn, self.next_run, next_state="DELIVER_PREPUSH",
                                      reason="fixture_change", context=ctx)
        self.corrupt = corrupt
        self.call("resume", self.next_run, rc=1)
        self.assertEqual([v["action"] for v in self.actions], ["repair", "push"])
        self.assertEqual(self.gh.head_sha(), self.head)
        self.assertFalse(self.scope.inspect()["pending"])


class TransportTests(unittest.TestCase):
    def test_marker_bytes_instead_of_just_exit_status(self):
        transport = probe.transport
        self.assertEqual(transport._git_source(), transport._SOURCE)
        with patch.object(transport, "_invoke", return_value=(0, b"")), self.assertRaises(ValueError):
            transport.measure()
        with patch.object(transport, "_invoke", return_value=(23, b"not the marker")), self.assertRaises(ValueError):
            transport.measure()
        with patch.object(transport, "_invoke", side_effect=[(r["exit_code"], r["stdout"].encode())
                                                           for r in transport.expected()]):
            self.assertEqual(transport.measure(), transport.expected())

    def test_endpoints_and_option_positions(self):
        pipe = 'git --no-replace-objects cat-file blob "\x24{OMB_DIFF_BASE}:runner/check.py" | '
        for flags in ("-i", "--interactive", "--label a=b -i", "--init --interactive --read-only"):
            command = pipe+"docker run "+flags+" "+probe.RUNTIME+" python3 -I -B -"
            self.assertEqual(cp.purpose(command, probe.RUNTIME, probe.SCRIPT), "git-stdin")
            with self.assertRaises(ValueError):
                cp.purpose(command.replace(" -I -B -", " -I -B runner/other.py -"), probe.RUNTIME, probe.SCRIPT)
            with self.assertRaises(ValueError):
                cp.purpose(command.replace("runner/check.py", "runner/wrong.py"), probe.RUNTIME, probe.SCRIPT)
        for flags in ("--label x=-i", "--label -i", "--label --interactive", "--workdir -i",
                      "--env OPT=--interactive", "--interactive=false", "--rm"):
            command = pipe+"docker run "+flags+" "+probe.RUNTIME+" python3 -B - -i"
            with self.assertRaises(ValueError):
                cp.purpose(command, probe.RUNTIME, probe.SCRIPT)

    def test_legacy_unit_is_scoped_to_positive_version_one(self):
        unit = "docker run "+probe.IMAGE+" unit"
        self.assertEqual(cp.purpose(unit, probe.IMAGE, probe.SCRIPT, version=1, name="positive"), "unittest")
        for params in ({}, dict(version=2, name="positive"), dict(version=1, name="experiments"),
                       dict(version=2, name="experiments"), dict(version=1, name="other")):
            with self.assertRaises(ValueError):
                cp.purpose(unit, probe.IMAGE, probe.SCRIPT, **params)

    def test_fresh_reports_cannot_substitute_archived_identity_or_marker(self):
        target = dict(after="local")
        cases = probe.cases(extended=True)
        observed = [dict(case=c["case"], bound=c["expected"], executed=False, preview=0 if c["expected"] else 2,
                         reason=None if c["expected"] else "invalid_merge_comparison") for c in cases["cases"]]
        report = dict(probe=probe._identity(), spec=cases, results=observed, target=target,
                      transport=probe.transport.expected(), disagreements=[])
        self.assertEqual(probe.validate(report, target, extended=True), [])
        for key, value in (("probe", dict(report["probe"], name="comparison-purpose-v1")),
                           ("transport", []), ("transport", report["transport"][::-1]),
                           ("spec", dict(cases, cases=cases["cases"][:-1]))):
            with self.assertRaises(ValueError):
                probe.validate(dict(report, **{key:value}), target, extended=True)
        with self.assertRaises(ValueError):
            probe.archived_defects(dict(report, probe=dict(report["probe"], name="comparison-purpose-v1")), target)
