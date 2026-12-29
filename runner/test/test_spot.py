"""Exercise the Runner and the actual guest process without a GCP account."""
import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from omb_runner import cli, spot, state_machine, store
from omb_runner.config import RunnerConfig
from omb_runner.spot import gce, policy, snapshot
from runner_test_case import IsolatedRunnerTestCase

C, A, B = policy.ZONES
CHECK = "test -x ./check && ./check"
OTHER = "test ! -e previous && echo next"


class Cloud:
    """Only replace the SDK and SSH transport. Run the shipped guest over pipes."""
    def __init__(self):
        self.actions = []
        self.checks = []
        self.requests = []
        self.fail = {}
        self.lost = set()
        self.standard_id = "103"
        self.stopped = True
        self.edit = None

    def __call__(self, argv, *, timeout, data=b""):
        def reply(obj=None, code=0, error=""):
            return subprocess.CompletedProcess(argv, code, json.dumps(obj).encode(), error.encode())

        if argv[0] == "gcloud":
            action, name = argv[3:5]
            zone = next(v.split("=")[1] for v in argv if v.startswith("--zone="))
            self.actions.append((zone, action))
            self.requests.append(argv)
            if (zone, action) in self.fail:
                return reply(code=1, error=self.fail[zone, action])
            if zone in self.lost:
                return reply(code=1, error=f"The resource 'projects/test-01/zones/{zone}/instances/{name}' was not found")
            if action == "describe":
                return reply({
                    "name": name, "zone": "zones/" + zone, "machineType": "machineTypes/e2-standard-8",
                    "labels": {"omb-attempt": name.removeprefix("omb-spot-")},
                    "id": {C: "101", A: "102", B: self.standard_id}[zone],
                    "status": "TERMINATED" if zone == B and self.stopped else "RUNNING",
                    "scheduling": {"provisioningModel": "STANDARD" if zone == B else "SPOT"},
                    "networkInterfaces": [{"accessConfigs": [{"natIP": "192.0.2.1"}]}],
                })
            if action == "get-guest-attributes":
                return reply([{"namespace": "hostkeys", "key": "ssh-ed25519", "value": "YWJj"}])
            if action == "start":
                self.stopped = False
            if action not in ("create", "start", "delete"):
                raise AssertionError(action)
            return reply([])
        assert argv[0] == "ssh" and "StrictHostKeyChecking=yes" in argv
        if argv[-1] == "true":
            return reply()
        zone = self.actions[-1][0]
        header = json.loads(data.split(b"\n", 1)[0])
        self.checks.append((zone, header["command"]))
        fault = self.fail.get(self.checks[-1])
        if fault in ("lost", "ssh"):
            if fault == "lost":
                self.lost.add(zone)
            return reply(code=255)
        proc = subprocess.run([sys.executable, *shlex.split(argv[-1])[1:]],
                              input=data, timeout=timeout, capture_output=True)
        if proc.returncode:
            raise AssertionError(proc.stderr.decode())
        if fault == "truncate":
            proc.stdout = proc.stdout[:-1]
        if fault == "stale":
            proc.stdout = proc.stdout.replace(header["id"].encode(), b"other-id")
        if self.edit:
            self.edit()
        return proc


class SpotTests(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), NEVER_FORWARD="private"))
        (self.home / "Developer/agent_machinery/runner/state").mkdir(parents=True)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.state = self.home / "state"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test Runner")
        self.git("config", "user.email", "test@example.org")
        (self.repo / ".gitignore").write_text("ignored\n")
        (self.repo / "ignored").write_text("must not leave the host")
        self.git("add", ".")
        self.git("commit", "-qm", "Base")
        self.git("checkout", "-qb", "test")
        check = self.repo / "check"
        check.write_text(
            "#!/bin/bash\nset -eu\ntest ! -e .git\ntest ! -e ignored\n"
            'test -z "${NEVER_FORWARD-}"\ntouch previous\necho checked\n'
        )
        check.chmod(0o755)
        self.git("add", ".")
        self.git("commit", "-qm", "Add check")
        self.sha = self.git("rev-parse", "HEAD")
        self.directory = self.home / ".config/omb-runner"
        self.directory.mkdir(parents=True)
        (self.home / "id").touch(mode=0o600)
        (self.home / "id.pub").write_text("ssh-ed25519 YWJj test\n")
        self.settings = dict(
            project="test-01", repo=str(self.repo), image="projects/test-01/global/images/linux-1",
            user="runner", key=str(self.home / "id"), standard="fallback", standard_id="103",
            standard_key="ssh-ed25519 YWJj", commands=[CHECK, OTHER, "exit 255", "sleep 5"],
            spot_rate=180_000, standard_rate=350_000, reuse=False,
        )
        self.write("spot.json", self.settings)
        self.budget(15)
        self.cloud = Cloud()
        self.enterContext(patch.object(gce, "_call", self.cloud))
        self.run_info = {"repo_root": str(self.repo), "current_sha": self.sha,
                         "run_id": "r1", "state": "VERIFYING", "authorized": True}
        self.ctx = {}
        spot.bind(self.ctx, str(self.repo), "normal", "pr")
        self.paths = [self.home / "logs" / f"{i}.log" for i in range(3)]

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def write(self, name, value):
        path = self.directory / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def budget(self, usd):
        self.write("spot-budget.json", {
            "project": "test-01", "month": datetime.now(UTC).strftime("%Y-%m"),
            "other_micro_usd": int(usd * policy.USD),
        })

    def batch(self, *commands, timeout=10):
        return spot.run_checks(self.run_info, self.ctx, list(commands),
                               self.paths[:len(commands)], {}, timeout)

    def test_guest_executes_fresh_snapshots_on_one_ephemeral_worker(self):
        results = self.batch(CHECK, OTHER)
        self.assertEqual([r["code"] for r in results], [0, 0])
        self.assertEqual([p.read_bytes() for p in self.paths[:2]], [b"checked\n", b"next\n"])
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, OTHER)])
        self.assertEqual(self.cloud.actions.count((C, "create")), 1)
        self.assertEqual(self.cloud.actions[-1], (C, "delete"))
        self.assertFalse((self.repo / "previous").exists())
        request = self.cloud.requests[0]
        for flag in ("--boot-disk-auto-delete", "--no-service-account", "--instance-termination-action=DELETE",
                     "--machine-type=e2-standard-8", "--provisioning-model=SPOT"):
            self.assertIn(flag, request)
        self.assertTrue(any(s.startswith("--max-run-duration=") for s in request))

    def test_capacity_then_interruption_replays_only_the_interrupted_check(self):
        self.cloud.fail[C, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS"
        self.cloud.fail[A, OTHER] = "lost"
        results = self.batch(CHECK, OTHER)
        self.assertEqual([r["zone"] for r in results], [A, B])
        self.assertEqual(self.cloud.checks, [(A, CHECK), (A, OTHER), (B, OTHER)])
        self.assertIn((B, "start"), self.cloud.actions)
        self.assertNotIn((B, "delete"), self.cloud.actions)
        self.assertNotIn((B, "stop"), self.cloud.actions)
        self.assertEqual([a["state"] for a in self.ctx["spot_report"]["attempts"]],
                         ["capacity", "lost", "finished"])

    def test_exit_255_is_a_check_failure_not_a_transport_error(self):
        result, = self.batch("exit 255")
        self.assertEqual((result["code"], result["timed_out"]), (255, False))
        self.assertEqual(self.cloud.checks, [(C, "exit 255")])

    def test_guest_timeout_does_not_replay(self):
        result, = self.batch("sleep 5", timeout=1)
        self.assertTrue(result["timed_out"])
        self.assertEqual(self.cloud.checks, [(C, "sleep 5")])

    def test_transport_and_evidence_errors_do_not_replay_or_accept_logs(self):
        for fault in ("ssh", "stale", "truncate"):
            with self.subTest(fault=fault):
                self.cloud.fail[C, CHECK] = fault
                with self.assertRaises(spot.Unavailable):
                    self.batch(CHECK)
                self.assertFalse(self.paths[0].exists())
                self.assertEqual(self.cloud.actions[-1], (C, "delete"))
        self.assertEqual(self.cloud.checks, [(C, CHECK)] * 3)

    def test_sdk_text_only_capacity_message_is_scoped_to_the_requested_zone(self):
        self.cloud.fail[C, "create"] = (
            f"The zone 'projects/test-01/zones/{C}' does not have\nenough resources available"
        )
        self.assertEqual(self.batch(CHECK)[0]["zone"], A)
        self.cloud.fail[C, "create"] = self.cloud.fail[C, "create"].replace(C, A)
        with self.assertRaisesRegex(spot.Unavailable, "create"):
            self.batch(CHECK)
        self.assertEqual(self.cloud.checks, [(A, CHECK)])

    def test_wrong_fallback_id_blocks_start(self):
        self.cloud.fail = {(z, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED" for z in (C, A)}
        self.cloud.standard_id = "999999"
        with self.assertRaisesRegex(spot.Unavailable, "identity"):
            self.batch(CHECK)
        self.assertEqual(self.cloud.actions, [(C, "create"), (A, "create"), (B, "describe")])

    def test_auth_error_is_terminal_and_redacted(self):
        self.cloud.fail[C, "create"] = "permission denied sensitive diagnostics"
        with self.assertRaises(spot.Unavailable) as error:
            self.batch(CHECK)
        self.assertNotIn("sensitive", str(error.exception))
        self.assertEqual(self.cloud.actions, [(C, "create")])

    def test_ambiguous_cleanup_leaves_conservative_hold(self):
        self.cloud.fail[C, "delete"] = "timeout"
        with self.assertRaisesRegex(spot.Unavailable, "delete"):
            self.batch(CHECK)
        with closing(sqlite3.connect(policy.Policy.read(str(self.repo)).ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertGreater(cost, 0)
        self.assertEqual(settled, 0)
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

    def test_refuse_dirty_untracked_or_linked_checkout_before_spending(self):
        file = self.repo / "extra"
        file.write_text("not tracked")
        with self.assertRaises(spot.Unavailable):
            self.batch(CHECK)
        file.unlink()
        file.symlink_to(self.home / "id.pub")
        self.git("add", ".")
        self.git("commit", "-qm", "link")
        self.run_info["current_sha"] = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(spot.Unavailable, "links"):
            self.batch(CHECK)
        self.assertFalse(self.cloud.actions)

    def test_clean_status_does_not_hide_mismatched_bytes(self):
        self.git("update-index", "--assume-unchanged", "check")
        (self.repo / "check").write_text("uncommitted")
        self.assertFalse(self.git("status", "--porcelain"))
        with self.assertRaisesRegex(spot.Unavailable, "bytes"):
            snapshot.package(str(self.repo), self.sha)

    def test_bad_configuration_or_unapproved_command_never_calls_provider(self):
        with self.assertRaises(spot.Unavailable):
            self.batch(CHECK, "echo unapproved")
        self.write("spot.json", {**self.settings, "spot_rate": 1})
        with self.assertRaisesRegex(spot.Unavailable, "changed"):
            self.batch(CHECK)
        (self.directory / "spot.json").chmod(0o644)
        with self.assertRaises(ValueError):
            policy.Policy.read(str(self.repo))
        self.assertFalse(self.cloud.actions)

    def test_reject_changes_while_check_runs(self):
        self.cloud.edit = lambda: (self.repo / "check").write_text("edited")
        with self.assertRaises(spot.Unavailable):
            self.batch(CHECK)
        self.assertEqual(self.cloud.actions[-1], (C, "delete"))

    def test_stale_budget_and_dry_run_cannot_start_worker(self):
        self.write("spot-budget.json", dict(project="test-01", month="2000-01", other_micro_usd=0))
        with self.assertRaisesRegex(spot.Unavailable, "month"):
            self.batch(CHECK)
        self.ctx["dry_run"] = True
        with self.assertRaisesRegex(spot.Unavailable, "ineligible"):
            self.batch(CHECK)
        self.assertFalse(self.cloud.actions)

    def test_second_controller_sees_in_flight_reservation(self):
        self.budget(59.5)
        cfg = policy.Policy.read(str(self.repo))
        with policy.reserve(cfg, 3600, urgent=False) as first:
            self.assertEqual(first.zones, (C, A))
            self.assertTrue(first.summary()["credit_warning"])
            with self.assertRaises(spot.ApprovalRequired), policy.reserve(cfg, 3600, urgent=False):
                self.fail("overcommitted a concurrent hold")
        with policy.reserve(cfg, 3600, urgent=False) as later:
            self.assertEqual(later.estimate, 59_500_000)

    def test_urgent_can_use_standard_at_fifty_but_still_pauses_at_sixty(self):
        self.budget(50)
        self.cloud.fail = {(z, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED" for z in (C, A)}
        self.cloud.stopped = False
        self.ctx["spot_checks"]["mode"] = "urgent"
        self.assertEqual(self.batch(CHECK)[0]["zone"], B)
        self.assertNotIn((B, "start"), self.cloud.actions)
        self.budget(60)
        with self.assertRaises(spot.ApprovalRequired):
            self.batch(CHECK)
        self.assertEqual(len(self.cloud.checks), 1)

    def test_no_reuse_of_approval_for_a_different_batch(self):
        self.budget(60)
        with self.assertRaises(spot.ApprovalRequired):
            self.batch(CHECK)
        spot.approve(self.ctx)
        with self.assertRaisesRegex(spot.Unavailable, "batch changed"):
            self.batch(OTHER)
        self.assertFalse(self.cloud.actions)

    def command(self, *args):
        f = io.StringIO()
        with redirect_stdout(f):
            status = cli.main(["--state-dir", str(self.state), *args])
        return status, json.loads(f.getvalue())

    def review(self, commands, *extra):
        profile = self.state / "repo-profiles/repo.json"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(json.dumps({
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1, "merge_review_profile": "codex-sol",
                "stages": {"slice": {}, "pr": {"test_commands": commands},
                           "merge": {"test_commands": ["true"]}},
            },
        }))
        return self.command("review", "--repo", str(self.repo), "--stage", "pr", *extra)

    def test_cli_credit_pause_and_resume_one_batch(self):
        self.budget(60)
        rc, paused = self.review([CHECK], "--spot-checks", "normal")
        self.assertEqual(rc, 11, paused)
        self.assertEqual(paused["pause_reason"], "spot_budget_approval")
        self.assertFalse(self.cloud.actions)
        rc, done = self.command("approve", "--run-id", paused["run_id"], "--run-now")
        self.assertEqual(rc, 0, done)
        self.assertEqual(done["state"], "DONE")
        self.assertEqual(self.cloud.checks, [(C, CHECK)])
        self.assertEqual(done["gate_summary"]["checks"]["verification"][0]["spot"]["zone"], C)

    def test_cli_after_partial_preemption_approve_only_remaining_work(self):
        self.budget(51)
        self.cloud.fail[C, OTHER] = "lost"
        self.cloud.fail[A, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        rc, paused = self.review([CHECK, OTHER], "--spot-checks", "normal")
        self.assertEqual(rc, 11, paused)
        self.assertNotIn((B, "describe"), self.cloud.actions)
        rc, done = self.command("approve", "--run-id", paused["run_id"], "--run-now")
        self.assertEqual(rc, 0, done)
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, OTHER), (B, OTHER)])

    def test_cli_infrastructure_failure_cannot_enter_fix_loop(self):
        self.cloud.fail[C, CHECK] = "ssh"
        rc, blocked = self.review([CHECK], "--spot-checks", "normal")
        self.assertEqual(rc, 1, blocked)
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertIn("transport", blocked["spot_report"]["message"])
        self.assertIsNone(blocked["gate_summary"])

    def test_cli_preview_and_default_do_not_need_cloud_configuration(self):
        (self.directory / "spot.json").unlink()
        rc, preview = self.review(["true"], "--spot-checks", "normal", "--preview-policy")
        self.assertEqual(rc, 0, preview)
        rc, done = self.review(["true"])
        self.assertEqual(rc, 0, done)
        self.assertNotIn("spot_report", done)
        self.assertFalse(self.cloud.actions)

    def test_cli_git_history_stays_local_and_approved_checks_keep_plan_order(self):
        diff = 'git diff --check "$OMB_DIFF_BASE"'
        self.write("spot.json", {**self.settings, "local_commands": [diff]})
        rc, done = self.review([diff, CHECK], "--spot-checks", "normal")
        self.assertEqual(rc, 0, done)
        self.assertEqual(self.cloud.checks, [(C, CHECK)])
        first, second = done["gate_summary"]["checks"]["verification"]
        self.assertNotIn("spot", first)
        self.assertEqual(second["spot"]["zone"], C)

    def test_cli_local_only_plan_does_not_consume_cloud_budget(self):
        self.write("spot.json", {**self.settings, "local_commands": ["true"]})
        self.budget(61)
        rc, done = self.review(["true"], "--spot-checks", "urgent")
        self.assertEqual(rc, 0, done)
        self.assertFalse(self.cloud.actions)
        self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())

    def test_preview_displays_routes_and_cost_without_a_reservation(self):
        self.budget(51)
        rc, view = self.review([CHECK], "--spot-checks", "normal", "--preview-policy")
        self.assertEqual(rc, 0, view)
        report = view["spot_preview"]
        self.assertEqual(report["routes"], [C, A])
        self.assertTrue(report["credit_warning"])
        self.assertFalse(report["needs_approval"])
        self.assertGreater(report["projected_month_usd"], 51)
        self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())
        self.assertFalse(self.cloud.actions)

    def test_approval_shows_the_same_maximum_as_the_resumed_reservation(self):
        self.budget(60)
        rc, view = self.review([CHECK], "--spot-checks", "normal", "--preview-policy")
        self.assertEqual(rc, 0, view)
        preview = view["spot_preview"]
        self.assertTrue(preview["needs_approval"])
        with self.assertRaises(spot.ApprovalRequired):
            self.batch(CHECK, timeout=600)
        self.assertEqual(self.ctx["spot_report"]["reserved_usd"], preview["reserved_usd"])
        spot.approve(self.ctx)
        self.batch(CHECK, timeout=600)
        self.assertEqual(self.ctx["spot_report"]["reserved_usd"], preview["reserved_usd"])
        self.assertEqual(self.ctx["spot_report"]["routes"], [C, A, B])

    def test_controller_lock_is_exclusive_and_reusable(self):
        with spot.controller(self.home) as first:
            self.assertTrue(first)
            with spot.controller(self.home) as duplicate:
                self.assertFalse(duplicate)
        with spot.controller(self.home) as next_owner:
            self.assertTrue(next_owner)

    def test_no_new_attempt_after_authorization_is_lost(self):
        self.cloud.fail[C, OTHER] = "lost"
        with self.assertRaisesRegex(spot.Unavailable, "lost the run"):
            spot.run_checks(self.run_info, self.ctx, [CHECK, OTHER], self.paths[:2], {}, 10,
                            guard=lambda _: C not in self.cloud.lost)
        self.assertNotIn((A, "create"), self.cloud.actions)
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, OTHER)])

    def test_reusing_an_already_consumed_override_does_not_spend_twice(self):
        self.budget(60)
        with self.assertRaises(spot.ApprovalRequired):
            self.batch(CHECK)
        spot.approve(self.ctx)
        replay = dict(self.ctx["spot_approval"])
        self.batch(CHECK)
        self.ctx["spot_approval"] = replay
        with self.assertRaises(spot.Unavailable):
            self.batch(CHECK)
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

    def test_gate_pause_reacquires_resource_leases_before_paying(self):
        self.budget(60)
        cfg = RunnerConfig(state_dir=self.state)
        conn = self.enterContext(closing(store.connect(self.state / "runs.sqlite3")))
        ctx = {**self.ctx, "task_snapshot": {"write_paths": [], "resources": ["compiler"],
                                            "verification": [CHECK]}}
        store.create_run(conn, run_id="r1", plan_id="p", task_id="t", repo_root=str(self.repo),
                         base_sha=self.sha, authorized=True, context=ctx, max_retries=0, now=100)
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
            store.commit_step(conn, "r1", next_state=state, reason="fixture", context=ctx, now=101)
        keys = store.build_resource_keys(str(self.repo), [], ["compiler"])
        store.acquire_leases(conn, run_id="r1", owner_step="GATING", resource_keys=keys, now=101)
        paused = state_machine.drive(conn, cfg, "r1", now_fn=lambda: 102)
        self.assertEqual(paused["state"], "PAUSED_APPROVAL", paused)
        self.assertFalse(self.cloud.actions)
        done = state_machine.approve_run(conn, cfg, "r1", run_now=True, now_fn=lambda: 103)
        self.assertEqual(done["state"], "DONE", done)
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

    def test_validation_of_incomplete_unittest_logs_still_runs_on_host(self):
        command = "echo incomplete-unittest"
        self.write("spot.json", {**self.settings, "commands": [command]})
        rc, blocked = self.review([command], "--spot-checks", "normal")
        self.assertEqual(rc, 1, blocked)
        self.assertEqual(blocked["gate_summary"]["failures"][0]["reason"], "unittest_log_unverified")
        self.assertEqual(self.cloud.checks, [(C, command)])

    def enable_reuse(self):
        self.write("spot.json", {**self.settings, "reuse": True})
        spot.bind(self.ctx, str(self.repo), "normal", "pr")
        return policy.Policy.read(str(self.repo))

    def test_idle_reuse_then_due_cleanup_of_exact_instance(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK)
            self.assertNotIn((C, "delete"), self.cloud.actions)
            original = self.ctx["spot_report"]["attempts"][0]
        with patch("time.time", return_value=1010):
            self.batch(OTHER)
            reused = self.ctx["spot_report"]["attempts"][0]
            self.assertTrue(reused["reused"])
            self.assertEqual(original["worker"], reused["worker"])
            self.assertEqual(self.cloud.actions.count((C, "create")), 1)
            self.assertEqual(self.cloud.actions.count((C, "get-guest-attributes")), 1)
        with patch("time.time", return_value=1609):
            self.assertEqual(spot.pool.release_due(), {})
        with patch("time.time", return_value=1610):
            self.assertEqual(spot.pool.release_due()["spot_cleanup"], {"released": [2], "failed": []})
            self.assertEqual(spot.pool.release_due(), {})
        self.assertEqual(self.cloud.actions.count((C, "delete")), 1)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)
            self.assertLess(db.execute("SELECT SUM(amount) FROM charges").fetchone()[0], 100_000)

    def test_warm_a_is_preferred_and_never_claimed_twice(self):
        cfg = self.enable_reuse()
        self.cloud.fail[C, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.batch(CHECK)
        self.batch(OTHER)
        self.assertEqual(self.cloud.actions.count((C, "create")), 1)
        self.assertTrue(self.ctx["spot_report"]["attempts"][0]["reused"])
        with policy.reserve(cfg, 60, urgent=False) as ticket:
            self.assertEqual(spot.pool.claim(cfg, 60, ticket).zone, A)
            self.assertIsNone(spot.pool.claim(cfg, 60, ticket))
        self.assertEqual(spot.pool.release_due(), {})

    def test_warm_worker_cannot_accept_work_beyond_its_deadline(self):
        cfg = self.enable_reuse()
        self.batch(CHECK)
        with policy.reserve(cfg, 60, urgent=False) as ticket:
            self.assertIsNone(spot.pool.claim(cfg, 10000, ticket))
            self.assertIsNotNone(spot.pool.claim(cfg, 60, ticket))

    def test_failed_cleanup_is_retried_and_never_claimed(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK)
        self.cloud.fail[C, "delete"] = "unexpected provider failure"
        with patch("time.time", return_value=1601):
            self.assertEqual(spot.pool.release_due()["spot_cleanup"]["failed"], [1])
        with policy.reserve(cfg, 60, urgent=False) as ticket:
            self.assertIsNone(spot.pool.claim(cfg, 60, ticket))
        self.cloud.fail.clear()
        self.assertEqual(spot.pool.release_due()["spot_cleanup"]["released"], [1])

    def test_cleanup_rejects_mismatched_identity_and_standard_zone(self):
        cfg = self.enable_reuse()
        self.batch(CHECK)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            item = json.loads(db.execute("SELECT data FROM idle").fetchone()[0])
            for changes in ({"id": "888"}, {"zone": B}):
                db.execute("UPDATE idle SET parked=0,data=?", (json.dumps({**item, **changes}),))
                db.commit()
                self.assertEqual(spot.pool.release_due()["spot_cleanup"]["failed"], [1])
        self.assertNotIn((C, "delete"), self.cloud.actions)
        self.assertNotIn((B, "delete"), self.cloud.actions)

    def test_resume_due_sweeps_without_a_quota_run(self):
        cfg = self.enable_reuse()
        rc, done = self.review([CHECK], "--spot-checks", "normal")
        self.assertEqual(rc, 0, done)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            db.execute("UPDATE idle SET parked=0")
            db.commit()
        rc, tick = self.command("resume", "--due")
        self.assertEqual(rc, 0, tick)
        self.assertEqual(tick["resumed_count"], 0)
        self.assertEqual(tick["spot_cleanup"]["released"], [1])

    def test_start_runs_coder_once_even_when_a_zone_is_reclaimed(self):
        from omb_runner.adapters import CliResult
        from test_state_machine import _seed_readiness

        # The normal planner and selector fixture run locally. Only the model call is stubbed.
        task = dict(task_id="T1", title="Add file", goal="Create the marker",
                    acceptance=["Marker exists"], write_paths=["marker"], read_paths=[],
                    resources=[], required_tools=["repository", "shell"], environment="local",
                    role="worker", requested_profile="agy-neon-high",
                    depends_on=[], verification=[CHECK, OTHER])
        plan = self.home / "plan.json"
        plan.write_text(json.dumps(dict(schema_version=1, plan_id="spot-test", project_root=str(self.repo),
                                        goal="Test worker recovery", tasks=[task])))
        readiness = _seed_readiness(self.home, ["agy-neon-high"], now=1000)
        self.cloud.fail[C, OTHER] = "lost"

        def coder(request, config):
            self.assertEqual(request.step_name, "exec")
            (self.repo / "marker").write_text("ok")
            self.git("add", "marker")
            self.git("commit", "-qm", "Create marker")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["marker"],
                                 "commit_sha": self.git("rev-parse", "HEAD"), "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        output = io.StringIO()
        with redirect_stdout(output), patch.object(state_machine, "run_cli", side_effect=coder) as model:
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--readiness", str(readiness), "--selector-state", str(self.home / "selector.sqlite3"),
                "--authorize", "--spot-checks", "normal", "--run-id", "codertest",
            ], now_fn=lambda: 1000)
        done = json.loads(output.getvalue())
        self.assertEqual(rc, 0, done)
        self.assertEqual(done["state"], "DONE")
        model.assert_called_once()
        self.assertEqual(done["spot_report"]["revision"], self.git("rev-parse", "HEAD"))
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, OTHER), (A, OTHER)])

    def test_ssh_file_preflight_happens_before_reserving_money(self):
        (self.home / "id").chmod(0o644)
        with self.assertRaisesRegex(spot.Unavailable, "permissions"):
            self.batch(CHECK)
        self.assertFalse(self.cloud.actions)
        self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())

    def test_exact_fifty_and_sixty_dollar_reservation_boundaries(self):
        cfg = policy.Policy.read(str(self.repo))
        full = policy.quote(cfg, 1800, urgent=True, estimate=0)
        restricted = policy.quote(cfg, 1800, urgent=False, estimate=50 * policy.USD - full.hold)
        self.assertEqual(restricted.zones, (C, A))
        limit = policy.quote(cfg, 1800, urgent=True, estimate=60 * policy.USD - full.hold)
        self.assertTrue(limit.needs_approval)

    def test_host_configuration_cannot_route_a_merge_through_spot(self):
        with self.assertRaisesRegex(ValueError, "merge"):
            spot.bind(self.ctx, str(self.repo), "normal", "merge")
        self.assertFalse(self.cloud.actions)

    def test_controller_loss_while_reusing_preserves_previous_vm_lifetime_hold(self):
        cfg = self.enable_reuse()
        self.batch(CHECK, timeout=3600)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            before, = db.execute("SELECT amount FROM charges WHERE rowid=1").fetchone()
            with self.assertRaises(InterruptedError), policy.reserve(cfg, 600, urgent=False) as ticket:
                self.assertIsNotNone(spot.pool.claim(cfg, 600, ticket))
                raise InterruptedError
            after, = db.execute("SELECT amount FROM charges WHERE rowid=1").fetchone()
            self.assertEqual(before, after)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)
