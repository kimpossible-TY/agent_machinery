"""Exercise the Runner and the actual guest process without a GCP account."""
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import selectors
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager, nullcontext, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from omb_runner import cli, integrations, private_lock, spot, state_machine, store
from omb_runner.config import RunnerConfig
from omb_runner.spot import gce, guest, policy, snapshot
from runner_test_case import IsolatedRunnerTestCase, vm_workspace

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
        self.ids = {}
        self.status = {}
        self.scheduling = {}
        self.transitions = {}
        self.delete_conflicts = set()
        self.stopped = True
        self.edit = None
        self.connect = gce._connect

    def __call__(self, argv, *, timeout, data=b""):
        def reply(obj=None, code=0, error=""):
            return subprocess.CompletedProcess(argv, code, json.dumps(obj).encode(), error.encode())

        if argv[0] == "gcloud":
            action, name = argv[3:5]
            zone = next(v.split("=")[1] for v in argv if v.startswith("--zone="))
            self.actions.append((zone, action))
            self.requests.append(argv)
            resource = f"projects/test-01/zones/{zone}/instances/{name}"
            if action == "describe" and self.checks and self.checks[-1][0] == zone:
                pending = self.transitions.get(self.checks[-1])
                if pending:
                    status = pending.pop(0)
                    if status is None:
                        self.lost.add(zone)
                    else:
                        self.status[zone] = status
            if (zone, action) in self.fail:
                return reply(code=1, error=self.fail[zone, action])
            if zone in self.lost:
                return reply(code=1, error=f"The resource '{resource}' was not found")
            if action in ("start", "delete") and name.isdigit() and name != self.ids.get(
                zone, {C: "101", A: "102", B: self.standard_id}[zone],
            ):
                return reply(code=1, error=f"The resource 'projects/test-01/zones/{zone}/instances/{name}' was not found")
            if action == "delete" and zone in self.delete_conflicts:
                return reply(code=1, error=f"An operation is already in progress for '{resource}'")
            if action == "describe":
                return reply({
                    "name": name, "zone": "zones/" + zone, "machineType": "machineTypes/e2-standard-8",
                    "labels": {"omb-attempt": name.removeprefix("omb-spot-")},
                    "id": self.ids.get(zone, {C: "101", A: "102", B: self.standard_id}[zone]),
                    "status": self.status.get(
                        zone, "TERMINATED" if zone == B and self.stopped else "RUNNING"
                    ),
                    "scheduling": self.scheduling.get(
                        zone, {"provisioningModel": "STANDARD" if zone == B else "SPOT"}
                    ),
                    "networkInterfaces": [{"accessConfigs": [{"natIP": "192.0.2.1"}]}],
                })
            if action == "get-guest-attributes":
                return reply([{"namespace": "hostkeys", "key": "ssh-ed25519", "value": "YWJj"}])
            if action == "start":
                if name.isdigit() and zone == B and name != self.standard_id:
                    return reply(code=1, error=f"The resource 'projects/test-01/zones/{zone}/instances/{name}' was not found")
                self.stopped = False
            if action not in ("create", "start", "delete"):
                raise AssertionError(action)
            return reply([])
        assert argv[0] == "ssh" and "StrictHostKeyChecking=yes" in argv
        if argv[-1] == "true":
            if fault := self.fail.get((self.actions[-1][0], "ssh-probe")):
                return reply(code=255, error=fault)
            return reply()
        zone = self.actions[-1][0]
        header = json.loads(data.split(b"\n", 1)[0])
        self.checks.append((zone, header["command"]))
        fault = self.fail.get(self.checks[-1])
        if fault == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        if fault == "link-reset":
            return reply(code=255, error="client_loop: send disconnect: Broken pipe")
        if fault == "host-key":
            return reply(code=255, error="Host key verification failed.")
        if fault == "unknown-network":
            return reply(code=255, error="ssh: Could not resolve hostname fake-host")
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

    @contextmanager
    def connect_batch(self, argv):
        if argv[0] != "ssh":
            with self.connect(argv) as transport:
                yield transport
            return
        assert "StrictHostKeyChecking=yes" in argv
        with self.connect([sys.executable, *shlex.split(argv[-1])[1:]]) as transport:
            transfer = transport.transfer

            def observe(data, deadline, *, count=None):
                if data:
                    header = json.loads(data.split(b"\n", 1)[0])
                    self.checks.append((B, header["command"]))
                return transfer(data, deadline, count=count)

            with patch.object(transport, "transfer", side_effect=observe):
                yield transport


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
        self.real_call = gce._call
        self.enterContext(patch.object(gce, "_call", self.cloud))
        self.enterContext(patch.object(gce, "_connect", self.cloud.connect_batch))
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

    def test_second_check_disconnect_waits_for_confirmed_preemption_and_resumes(self):
        for fault in ("link-reset", "timeout"):
            for status in ("STOPPING", "TERMINATED", None):
                with self.subTest(fault=fault, status=status):
                    cloud = Cloud()
                    cloud.fail[C, OTHER] = fault
                    cloud.transitions[C, OTHER] = ["RUNNING", status]
                    with patch.object(gce, "_call", cloud):
                        results = self.batch(CHECK, OTHER)
                    self.assertEqual([result["zone"] for result in results], [C, A])
                    self.assertEqual(cloud.checks, [(C, CHECK), (C, OTHER), (A, OTHER)])
                    self.assertEqual([p.read_bytes() for p in self.paths[:2]], [b"checked\n", b"next\n"])
                    self.assertEqual(self.ctx["spot_report"]["attempts"][0]["state"], "lost")
                    self.assertFalse(cloud.transitions[C, OTHER])

    def test_second_check_transport_failure_never_replays_without_trusted_evidence(self):
        for fault in ("link-reset", "timeout", "host-key", "unknown-network"):
            with self.subTest(fault=fault):
                cloud = Cloud()
                cloud.fail[C, OTHER] = fault
                if fault == "host-key":
                    cloud.transitions[C, OTHER] = ["RUNNING", "STOPPING", "STOPPING"]

                def call(argv, **kwargs):
                    result = cloud(argv, **kwargs)
                    if argv[:4] == ["gcloud", "compute", "instances", "delete"] and not result.returncode:
                        cloud.lost.add(C)  # The controller's cleanup removed a VM we did not confirm lost.
                    return result

                with patch.object(gce, "_call", side_effect=call), self.assertRaises(spot.Unavailable):
                    self.batch(CHECK, OTHER)
                self.assertEqual(cloud.checks, [(C, CHECK), (C, OTHER)])
                self.assertNotIn((A, "create"), cloud.actions)
                self.assertIn(C, cloud.lost)
                self.assertEqual(self.paths[0].read_bytes(), b"checked\n")
                self.assertFalse(self.paths[1].exists())

    def test_competing_delete_waits_for_exact_spot_resource_to_disappear(self):
        self.cloud.fail[C, OTHER] = "link-reset"
        self.cloud.transitions[C, OTHER] = ["RUNNING", "STOPPING", "STOPPING", "STOPPING", None]
        self.cloud.scheduling[C] = {"provisioningModel": "SPOT", "instanceTerminationAction": "DELETE"}
        self.cloud.delete_conflicts.add(C)

        results = self.batch(CHECK, OTHER)

        self.assertEqual([result["zone"] for result in results], [C, A])
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, OTHER), (A, OTHER)])
        delete = self.cloud.actions.index((C, "delete"))
        next_create = self.cloud.actions.index((A, "create"))
        self.assertIn((C, "describe"), self.cloud.actions[delete + 1:next_create])
        self.assertIn(C, self.cloud.lost)

    def test_delete_requeries_after_running_precheck_races_automatic_delete(self):
        self.cloud.transitions[C, CHECK] = ["RUNNING", None]
        self.cloud.delete_conflicts.add(C)
        results = self.batch(CHECK)
        self.assertEqual(results[0]["zone"], C)
        delete = self.cloud.actions.index((C, "delete"))
        self.assertIn((C, "describe"), self.cloud.actions[delete + 1:])
        self.assertIn(C, self.cloud.lost)
        cfg = policy.Policy.read(str(self.repo))
        with closing(sqlite3.connect(cfg.ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertGreater(cost, 0)
        self.assertEqual(settled, 1)

    def test_unconfirmed_competing_delete_keeps_hold_and_prevents_failover(self):
        self.cloud.fail[C, OTHER] = "link-reset"
        self.cloud.transitions[C, OTHER] = ["RUNNING", "STOPPING", "STOPPING"]
        self.cloud.scheduling[C] = {"provisioningModel": "SPOT", "instanceTerminationAction": "DELETE"}
        self.cloud.delete_conflicts.add(C)

        def wrong_resource_after_delete(argv, **kwargs):
            if argv[:4] == ["gcloud", "compute", "instances", "describe"] and (C, "delete") in self.cloud.actions:
                self.cloud.fail[C, "describe"] = (
                    f"The resource 'projects/test-01/zones/{C}/instances/unrelated' was not found"
                )
            return self.cloud(argv, **kwargs)

        with patch.object(gce, "_call", side_effect=wrong_resource_after_delete):
            with self.assertRaises(spot.Unavailable):
                self.batch(CHECK, OTHER)

        self.assertIn((C, "delete"), self.cloud.actions)
        self.assertNotIn((A, "create"), self.cloud.actions)
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, OTHER)])
        with closing(sqlite3.connect(policy.Policy.read(str(self.repo)).ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertGreater(cost, 0)
        self.assertEqual(settled, 0)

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

    def test_confirmed_spot_deletion_settles_ssh_failures_without_reserving_unused_routes(self):
        ledger = policy.Policy.read(str(self.repo)).ledger
        self.cloud.fail[C, "ssh-probe"] = "Permission denied (publickey)."
        with self.assertRaisesRegex(spot.Unavailable, "authentication"):
            self.batch(CHECK)
        self.assertEqual(self.cloud.actions[-1], (C, "delete"))
        self.assertEqual(self.cloud.checks, [])

        self.cloud.actions.clear()
        self.cloud.fail.clear()
        self.cloud.fail[C, CHECK] = "host-key"
        with self.assertRaisesRegex(spot.Unavailable, "transport"):
            self.batch(CHECK)
        self.assertEqual(self.cloud.actions[-1], (C, "delete"))
        self.assertEqual(self.cloud.checks, [(C, CHECK)])
        self.assertTrue(all(zone == C for zone, _ in self.cloud.actions))

        with closing(sqlite3.connect(ledger)) as db:
            cost = policy.charge(self.settings["spot_rate"], 60)
            self.assertEqual(db.execute("SELECT amount, settled FROM charges ORDER BY rowid").fetchall(),
                             [(cost, 1), (cost, 1)])

    def test_failed_ssh_on_reused_spot_refunds_prior_idle_hold_after_deletion(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK)
        self.cloud.actions.clear()
        self.cloud.fail[C, "ssh-probe"] = "Permission denied (publickey)."
        with patch("time.time", return_value=1090):
            with self.assertRaisesRegex(spot.Unavailable, "authentication"):
                self.batch(OTHER)
        self.assertEqual(self.cloud.actions, [(C, "describe"), (C, "describe"), (C, "delete")])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone(), (0,))
            cost = policy.charge(cfg.spot_rate, 60)
            self.assertEqual(db.execute("SELECT amount, settled FROM charges ORDER BY rowid").fetchall(),
                             [(cost + policy.charge(cfg.spot_rate, 90), 1), (cost, 1)])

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

    def test_spot_preflight_does_not_accept_a_changed_paid_log(self):
        commit_step = store.commit_step

        def replace_log_after_preflight(*args, **kwargs):
            run = commit_step(*args, **kwargs)
            if kwargs.get("reason") == "policy_preflight_passed":
                record, = run["context"]["verification_preflight"]["results"]
                Path(record["log_path"]).write_text("replaced log\n")
            return run

        with patch.object(store, "commit_step", side_effect=replace_log_after_preflight):
            rc, result = self.review([CHECK], "--spot-checks", "normal")
        self.assertEqual(rc, 1, result)
        self.assertIn({"gate": "verification", "reason": "spot_preflight_log_changed"},
                      result["gate_summary"]["failures"])
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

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

    def test_cli_streams_local_log_hash_before_and_after_fallback_approval(self):
        local = "head -c 1048576 /dev/zero"
        self.write("spot.json", {**self.settings, "local_commands": [local]})
        self.budget(51)
        self.cloud.fail[C, OTHER] = "lost"
        self.cloud.fail[A, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        read_bytes = Path.read_bytes

        def reject_whole_log_read(path):
            if path.name.endswith("-0.log") and path.parent.name == "logs":
                raise AssertionError("local evidence must be hashed without reading the entire log")
            return read_bytes(path)

        with patch.object(Path, "read_bytes", reject_whole_log_read):
            rc, paused = self.review([local, CHECK, OTHER], "--spot-checks", "normal")
            self.assertEqual(rc, 11, paused)
            rc, done = self.command("approve", "--run-id", paused["run_id"], "--run-now")
        self.assertEqual(rc, 0, done)
        first, *_ = done["gate_summary"]["checks"]["verification"]
        self.assertEqual(Path(first["log_path"]).stat().st_size, 1048576)
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, OTHER), (B, OTHER)])

    def test_standard_slot_remains_locked_during_interleaved_local_check(self):
        lock = self.home / "Developer/agent_machinery/runner/state/locks/run-slot-0.lock"
        probe = (
            "import fcntl, sys\n"
            "with open(sys.argv[1], 'rb') as lock:\n"
            "    try:\n"
            "        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    except BlockingIOError:\n"
            "        sys.exit(0)\n"
            "    sys.exit('standard Runner slot is idle')\n"
        )
        local = shlex.join([sys.executable, "-c", probe, str(lock)])
        self.write("spot.json", {**self.settings, "local_commands": [local]})
        self.cloud.fail = {(z, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED" for z in (C, A)}
        self.cloud.stopped = False

        rc, done = self.review([CHECK, local, OTHER], "--spot-checks", "normal")

        self.assertEqual(rc, 0, done)
        self.assertEqual(self.cloud.checks, [(B, CHECK), (B, OTHER)])
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_standard_session_releases_slot_when_local_check_cannot_start(self):
        local = "true"
        self.write("spot.json", {**self.settings, "local_commands": [local]})
        self.cloud.fail = {(z, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED" for z in (C, A)}
        self.cloud.stopped = False
        with patch.object(integrations, "run_verification_command", side_effect=OSError("spawn failed")):
            rc, blocked = self.review([CHECK, local, OTHER], "--spot-checks", "normal")

        self.assertEqual(rc, 1, blocked)
        self.assertEqual(self.cloud.checks, [(B, CHECK)])
        lock = self.home / "Developer/agent_machinery/runner/state/locks/run-slot-0.lock"
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_idle_timer_and_standard_guest_exclude_each_other_through_poweroff(self):
        # Keep the host checkout independent of the simulated VM user's home.
        guest_home = Path(self.enterContext(vm_workspace()))
        (guest_home / "Developer/agent_machinery/runner/state").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, HOME=str(guest_home)))
        path = Path(__file__).resolve().parents[1] / "scripts/vm-idle-autostop.py"
        spec = importlib.util.spec_from_file_location("idle_autostop", path)
        idle = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(idle)
        self.assertEqual(idle.SHUTDOWN_PENDING, private_lock.SHUTDOWN_PENDING)
        marker = guest_home / "poweroff.pending"
        self.enterContext(patch.object(idle, "SHUTDOWN_PENDING", marker))
        self.enterContext(patch.object(idle, "_uptime_sec", return_value=3600))
        boot = guest_home / "boot-id"
        boot.write_bytes(b"test-boot")
        self.enterContext(patch.object(idle, "BOOT_ID_PATH", boot))
        self.enterContext(patch.object(idle, "_VM_MACHINERY_ROOT_FILE", guest_home / "no-vm-root"))
        getpwnam = self.enterContext(
            patch.object(idle.pwd, "getpwnam", return_value=SimpleNamespace(
                pw_dir=str(guest_home), pw_uid=os.getuid(), pw_gid=os.getgid(), pw_name="runner"))
        )
        self.enterContext(patch.object(idle, "_recent_pty_activity", return_value=False))
        poweroffs = []

        def request_poweroff(argv, *, check):
            poweroffs.append((argv, check))

        self.enterContext(patch.object(idle, "subprocess", SimpleNamespace(run=request_poweroff)))

        argv, _ = self.standard_guest_request("true")
        with self.cloud.connect_batch(argv) as transport:
            deadline = time.monotonic() + 10
            self.assertEqual(transport.transfer(b"", deadline, count=len(guest.BATCH_READY)), guest.BATCH_READY)
            self.assertEqual(idle.main(["--user", "runner"]), 0)
            self.assertEqual(poweroffs, [])
            self.assertEqual(transport.finish(deadline).returncode, 0)

        entry = (
            f"SHUTDOWN_PENDING = Path({str(marker)!r})\n"
            "print('guest started', file=sys.stderr, flush=True)\n"
            "execute_batch(wait_group, terminate_process_group, open_lock_file, 0, 10)"
        )
        argv = [sys.executable, "-I", "-c", gce._guest_program(entry)]
        process = None

        def check_database(*_args):
            nonlocal process
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            with selectors.DefaultSelector() as selector:
                selector.register(process.stderr, selectors.EVENT_READ)
                self.assertTrue(selector.select(5), "guest process did not start")
                self.assertEqual(process.stderr.readline(), b"guest started\n")
                selector.unregister(process.stderr)
                selector.register(process.stdout, selectors.EVENT_READ)
                self.assertFalse(selector.select(0.25), "guest admitted during the idle decision")
            return False

        try:
            with patch.object(idle, "_db_has_active_or_due_work", side_effect=check_database):
                self.assertEqual(idle.main(["--user", "runner"]), 0)
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(stdout, b"")
            self.assertIn(b"standard Runner VM is powering off", stderr)
            self.assertNotEqual(process.returncode, 0)
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.communicate()
        self.assertEqual(poweroffs, [(["/sbin/poweroff"], True)])
        self.assertEqual(getpwnam.call_count, 2)
        getpwnam.assert_called_with("runner")
        with patch.object(private_lock, "SHUTDOWN_PENDING", marker), patch.dict(os.environ, OMB_VM_CAPACITY="1"):
            with self.assertRaisesRegex(OSError, "powering off"):
                with state_machine._acquire_run_slot_lock(RunnerConfig(state_dir=self.state, max_concurrent_runs=2)):
                    self.fail("Runner admitted after poweroff was queued")

    def test_standard_guest_releases_slot_if_batch_input_stalls(self):
        entry = "execute_batch(wait_group, terminate_process_group, open_lock_file, 0, 2)"
        argv = [sys.executable, "-I", "-c", gce._guest_program(entry)]
        with self.cloud.connect(argv) as transport:
            deadline = gce.time.monotonic() + 10
            self.assertEqual(transport.transfer(b"", deadline, count=len(guest.BATCH_READY)), guest.BATCH_READY)
            with self.assertRaisesRegex(spot.Unavailable, "incomplete standard batch response"):
                transport.transfer(b"", deadline, count=4)
            self.assertIn(b"standard batch connection timed out", transport.finish(deadline).stderr)
        lock = self.home / "Developer/agent_machinery/runner/state/locks/run-slot-0.lock"
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def standard_guest_request(self, command):
        data = snapshot.package(str(self.repo), self.sha)
        header = {"id": "disconnect", "command": command, "timeout": 60, "env": {},
                  "snapshot": hashlib.sha256(data).hexdigest()}
        payload = json.dumps(header).encode() + b"\n" + data
        entry = f"execute_batch(wait_group, terminate_process_group, open_lock_file, {len(data)}, 60)"
        remote = shlex.join(["python3", "-I", "-c", gce._guest_program(entry)])
        return ["ssh", "-o", "StrictHostKeyChecking=yes", remote], payload

    def test_standard_guest_terminates_active_check_on_controller_eof(self):
        marker = self.home / "started"
        command = f"echo started > {shlex.quote(str(marker))}; exec sleep 60"
        argv, payload = self.standard_guest_request(command)
        with self.cloud.connect_batch(argv) as transport:
            deadline = time.monotonic() + 10
            self.assertEqual(transport.transfer(b"", deadline, count=len(guest.BATCH_READY)), guest.BATCH_READY)
            # Send the request, then disconnect once the real shell command starts.
            transport.transfer(payload, deadline, count=0)
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists())
            result = transport.finish(time.monotonic() + 10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"standard batch connection closed during check", result.stderr)
        lock = self.home / "Developer/agent_machinery/runner/state/locks/run-slot-0.lock"
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_standard_guest_reaps_active_child_before_unlock_on_term_or_hup(self):
        lock = self.home / "Developer/agent_machinery/runner/state/locks/run-slot-0.lock"
        child = (
            "import fcntl, os, signal, sys, time\n"
            "from pathlib import Path\n"
            "started, marker, lock, cleanup = map(Path, sys.argv[1:])\n"
            "def terminate(*_args):\n"
            "    time.sleep(0.15)\n"
            "    with lock.open('rb') as stream:\n"
            "        try:\n"
            "            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "        except BlockingIOError:\n"
            "            cleanup.write_text('held')\n"
            "        else:\n"
            "            cleanup.write_text('released')\n"
            "    raise SystemExit(143)\n"
            "signal.signal(signal.SIGTERM, terminate)\n"
            "ready = started.with_suffix('.tmp')\n"
            "ready.write_text(str(os.getpid()))\n"
            "ready.replace(started)\n"
            "time.sleep(4)\n"
            "marker.write_text('orphan survived')\n"
        )
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig.name):
                started, marker, cleanup = (self.home / f"{sig.name}-{name}"
                                            for name in ("started", "marker", "cleanup"))
                command = "exec " + shlex.join([sys.executable, "-c", child, *map(str, (started, marker, lock, cleanup))])
                argv, payload = self.standard_guest_request(command)
                with self.cloud.connect_batch(argv) as transport:
                    deadline = time.monotonic() + 10
                    self.assertEqual(transport.transfer(b"", deadline, count=len(guest.BATCH_READY)), guest.BATCH_READY)
                    transport.transfer(payload, deadline, count=0)
                    while not started.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(started.exists())
                    started_at = time.monotonic()
                    pid = int(started.read_text())
                    self.assertNotEqual(pid, transport.proc.pid)
                    self.assertEqual(os.getsid(pid), pid)
                    time.sleep(1.5)
                    transport.proc.send_signal(sig)
                    # Keep stdin open so controller EOF cannot clean up on the signal's behalf.
                    code = transport.proc.wait(timeout=5)
                    with lock.open("rb") as stream:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        try:
                            os.killpg(pid, 0)
                        except ProcessLookupError:
                            group_reaped = True
                        else:
                            group_reaped = False
                    time.sleep(max(0, started_at + 4.1 - time.monotonic()))
                    self.assertNotEqual(code, 0)
                    self.assertFalse(marker.exists())
                    self.assertTrue(group_reaped)
                    self.assertEqual(cleanup.read_text(), "held")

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
        cfg = policy.Policy.read(str(self.repo))
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT amount, settled FROM charges").fetchone(),
                             (policy.charge(cfg.spot_rate, 60), 1))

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

    def seed_spot_gate(self, conn, run_id):
        task = {"write_paths": ["check"], "resources": ["compiler"], "verification": [CHECK]}
        ctx = {**self.ctx, "task_snapshot": task, "last_worker_result": {"commit_sha": self.sha}}
        store.create_run(conn, run_id=run_id, plan_id="p", task_id="t", repo_root=str(self.repo),
                         base_sha=self.git("rev-parse", "HEAD^"), authorized=True, context=ctx, max_retries=0, now=100)
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
            store.commit_step(conn, run_id, next_state=state, reason="fixture",
                              context=ctx, current_sha=self.sha, now=101)
        keys = store.build_resource_keys(str(self.repo), task["write_paths"], task["resources"])
        self.assertTrue(store.acquire_leases(conn, run_id=run_id, owner_step="GATING", resource_keys=keys, now=101)[0])
        return keys

    def test_gate_pause_reacquires_resource_leases_before_paying(self):
        self.budget(60)
        cfg = RunnerConfig(state_dir=self.state)
        conn = self.enterContext(closing(store.connect(self.state / "runs.sqlite3")))
        self.seed_spot_gate(conn, "r1")
        paused = state_machine.drive(conn, cfg, "r1", now_fn=lambda: 102)
        self.assertEqual(paused["state"], "PAUSED_APPROVAL", paused)
        self.assertFalse(self.cloud.actions)
        done = state_machine.approve_run(conn, cfg, "r1", run_now=True, now_fn=lambda: 103)
        self.assertEqual(done["state"], "DONE", done)
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

    def test_approve_run_now_waits_for_paused_controller_to_release_lock(self):
        self.budget(60)
        cfg = RunnerConfig.from_env(state_dir=self.state)
        conn = self.enterContext(closing(store.connect(cfg.db_path)))
        self.seed_spot_gate(conn, "r1")
        release = store.release_waiting_run

        def approve_before_release(db, run_id, pid):
            paused = store.load_run(db, run_id)
            self.assertEqual(paused["state"], "PAUSED_APPROVAL")
            self.assertIsNone(paused["owner_pid"])
            self.assertEqual(self.command("approve", "--run-id", run_id, "--run-now")[0], 11)
            rc, busy = self.command("approve", "--run-id", run_id)
            self.assertEqual(rc, 2, busy)
            self.assertEqual(busy["error"], "spot_controller_busy")
            self.assertEqual(store.load_run(db, run_id), paused)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM resource_leases").fetchone()[0], 0)
            release(db, run_id, pid)

        with patch.object(store, "release_waiting_run", side_effect=approve_before_release):
            paused = state_machine.drive(conn, cfg, "r1", now_fn=lambda: 102)
        self.assertEqual(paused["state"], "PAUSED_APPROVAL")
        self.assertFalse(self.cloud.actions)
        rc, done = self.command("approve", "--run-id", "r1", "--run-now")
        self.assertEqual(rc, 0, done)
        self.assertEqual(done["state"], "DONE")
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

    def test_resume_detects_busy_controller_during_approval_without_run_now(self):
        self.budget(60)
        cfg = RunnerConfig.from_env(state_dir=self.state)
        conn = self.enterContext(closing(store.connect(cfg.db_path)))
        self.seed_spot_gate(conn, "r1")
        self.assertEqual(state_machine.drive(conn, cfg, "r1", now_fn=lambda: 102)["state"], "PAUSED_APPROVAL")
        commit = store.commit_step

        def resume_after_approval(db, run_id, **kwargs):
            result = commit(db, run_id, **kwargs)
            if kwargs["reason"] == "operator_approved":
                self.assertEqual(result["state"], "GATING")
                self.assertIsNone(result["owner_pid"])
                rc, busy = self.command("resume", "--run-id", run_id)
                self.assertEqual(rc, 2, busy)
                self.assertEqual(busy["error"], "spot_controller_busy")
            return result

        with patch.object(store, "commit_step", side_effect=resume_after_approval):
            rc, approved = self.command("approve", "--run-id", "r1")
        self.assertEqual(rc, 0, approved)
        self.assertFalse(self.cloud.actions)
        rc, done = self.command("resume", "--run-id", "r1")
        self.assertEqual(rc, 0, done)
        self.assertEqual(done["state"], "DONE")
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

    def test_quota_resume_waits_for_paused_controller_to_release_lock(self):
        cfg = RunnerConfig.from_env(state_dir=self.state)
        conn = self.enterContext(closing(store.connect(cfg.db_path)))
        store.create_run(conn, run_id="quota-handoff", plan_id="p", task_id="t",
                         repo_root=str(self.repo), base_sha=self.sha, authorized=False,
                         context={**self.ctx, "task_snapshot": {}}, max_retries=0, now=100)
        ticket = state_machine.capacity.Ticket()
        ticket.expired = True
        release = store.release_waiting_run

        def resume_before_release(db, run_id, pid):
            paused = store.load_run(db, run_id)
            self.assertEqual(paused["state"], "PAUSED_QUOTA")
            self.assertIsNone(paused["owner_pid"])
            self.assertEqual(self.command("resume", "--run-id", run_id)[0], 10)
            self.assertEqual(store.load_run(db, run_id), paused)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM resource_leases").fetchone()[0], 0)
            release(db, run_id, pid)

        with (patch.object(state_machine.capacity, "admit", return_value=nullcontext(ticket)),
              patch.object(store, "release_waiting_run", side_effect=resume_before_release)):
            paused = state_machine.drive(conn, cfg, "quota-handoff", now_fn=lambda: 101)
        self.assertEqual(paused["state"], "PAUSED_QUOTA")
        with patch.object(integrations, "repo_status", return_value=(1, None, "fixture error")):
            rc, resumed = self.command("resume", "--run-id", "quota-handoff")
        self.assertEqual(rc, 1, resumed)
        self.assertEqual(resumed["state"], "BLOCKED")
        events = store.list_transition_events(conn, "quota-handoff")
        self.assertEqual(sum(event["reason"] == "vm_capacity_retry" for event in events), 1)
        self.assertEqual(events[-1]["reason"], "repo_status_failed")

    def test_validation_of_incomplete_unittest_logs_still_runs_on_host(self):
        command = "echo incomplete-unittest"
        self.write("spot.json", {**self.settings, "commands": [command]})
        rc, blocked = self.review([command], "--spot-checks", "normal")
        self.assertEqual(rc, 1, blocked)
        self.assertEqual(blocked["gate_summary"]["failures"][0]["reason"], "unittest_log_unverified")
        self.assertEqual(self.cloud.checks, [(C, command)])

    def test_spot_is_reused_only_after_host_accepts_required_logs(self):
        incomplete = "echo incomplete-unittest"
        complete = "python3 -m unittest discover -s tests"
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_smoke.py").write_text(
            "import unittest\n"
            "class Smoke(unittest.TestCase):\n"
            "    def test_smoke(self):\n"
            "        self.assertTrue(True)\n"
        )
        self.git("add", "tests")
        self.git("commit", "-qm", "Add smoke test")
        self.write("spot.json", {**self.settings, "commands": [incomplete, complete], "reuse": True})
        cfg = policy.Policy.read(str(self.repo))

        rc, blocked = self.review([incomplete], "--spot-checks", "normal")
        self.assertEqual(rc, 1, blocked)
        self.assertEqual(blocked["gate_summary"]["failures"][0]["reason"], "unittest_log_unverified")
        self.assertIn((C, "delete"), self.cloud.actions)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)

        rc, done = self.review([complete], "--spot-checks", "normal")
        self.assertEqual(rc, 0, done)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 1)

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

    def test_resume_due_skips_corrupt_json_rows_for_resume_and_spot_cleanup(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            rc, done = self.review([CHECK], "--spot-checks", "normal")
        self.assertEqual(rc, 0, done)
        ctx = {"task_snapshot": {"verification": ["true"]}}
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            for run_id in ("q-valid", "q-corrupt", "old-corrupt"):
                store.create_run(
                    conn, run_id=run_id, plan_id="p", task_id="t", repo_root=str(self.repo),
                    base_sha=self.sha, authorized=True, context=ctx, max_retries=0, now=1000,
                )
                if run_id != "old-corrupt":
                    store.commit_step(
                        conn, run_id, next_state="PAUSED_QUOTA", reason="quota",
                        pause_reason="quota_exhausted", resume_after=1200, context=ctx, now=1000,
                    )
            conn.execute(
                "UPDATE runs SET context_json='{' WHERE run_id IN ('q-corrupt', 'old-corrupt')"
            )
            conn.commit()
        resumed = []

        def fake_resume(conn, config, run_id, *, expected_run, now_fn=None):
            self.assertEqual(expected_run, store.load_run(conn, run_id))
            resumed.append(run_id)
            return {"run_id": run_id, "state": "DONE"}

        out = io.StringIO()
        with redirect_stdout(out), patch.object(state_machine, "resume_run", side_effect=fake_resume):
            rc = cli.main(["--state-dir", str(self.state), "resume", "--due"], now_fn=lambda: 1601)
        result = json.loads(out.getvalue())
        self.assertEqual(rc, 0, result)
        self.assertEqual(resumed, ["q-valid"])
        self.assertEqual(result["resumed_count"], 1)
        self.assertEqual(result["spot_cleanup"]["released"], [1])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)

    def start_worker(self, coder, commands, *args, write_paths=None, expected_calls=1):
        from test_state_machine import _seed_readiness

        # The normal planner and selector fixture run locally. Only the model call is stubbed.
        task = dict(task_id="T1", title="Add file", goal="Create the marker",
                    acceptance=["Marker exists"], write_paths=write_paths or ["marker"], read_paths=[],
                    resources=[], required_tools=["repository", "shell"], environment="local",
                    role="worker", requested_profile="agy-neon-high",
                    depends_on=[], verification=commands)
        plan = self.home / "plan.json"
        plan.write_text(json.dumps(dict(schema_version=1, plan_id="spot-test", project_root=str(self.repo),
                                        goal="Test worker recovery", tasks=[task])))
        readiness = _seed_readiness(self.home, ["agy-neon-high"], now=1000)
        output = io.StringIO()
        with redirect_stdout(output), patch.object(state_machine, "run_cli", side_effect=coder) as model:
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--readiness", str(readiness), "--selector-state", str(self.home / "selector.sqlite3"),
                "--authorize", "--run-id", "codertest", *args,
            ], now_fn=lambda: 1000)
        self.assertEqual(model.call_count, expected_calls, output.getvalue())
        return rc, json.loads(output.getvalue())

    def test_start_runs_coder_once_even_when_a_zone_is_reclaimed(self):
        from omb_runner.adapters import CliResult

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

        rc, done = self.start_worker(coder, [CHECK, OTHER], "--spot-checks", "normal")
        self.assertEqual(rc, 0, done)
        self.assertEqual(done["state"], "DONE")
        self.assertEqual(done["spot_report"]["revision"], self.git("rev-parse", "HEAD"))
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, OTHER), (A, OTHER)])

    def test_committed_out_of_scope_changes_fail_before_spot_reservation_or_transfer(self):
        from omb_runner.adapters import CliResult

        def coder(request, config):
            (self.repo / "marker").write_text("ok")
            (self.repo / "outside.txt").write_text("escape")
            self.git("add", "marker", "outside.txt")
            self.git("commit", "-qm", "Commit outside write_paths")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["marker", "outside.txt"],
                                 "commit_sha": self.git("rev-parse", "HEAD"), "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        # Without verification_policy (gating path)
        rc, result = self.start_worker(coder, [CHECK], "--max-retries", "0", "--spot-checks", "normal")
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["gate_summary"]["checks"]["repo_status"]["unexpected_paths"], ["outside.txt"])
        self.assertTrue(any(f.get("gate") == "write_scope" for f in result["gate_summary"]["failures"]))
        self.assertFalse(self.cloud.actions)
        self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())

    def test_committed_out_of_scope_changes_fail_in_preflight_before_spot_reservation(self):
        from omb_runner.adapters import CliResult

        (self.repo / ".omb-runner.json").write_text(json.dumps({
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "agy-neon-high",
                "stages": {
                    "slice": {"test_commands": [CHECK]},
                    "pr": {"test_commands": [CHECK]},
                    "merge": {"test_commands": [CHECK]},
                },
            }
        }))
        self.git("add", ".omb-runner.json")
        self.git("commit", "-qm", "Add policy")
        self.sha = self.git("rev-parse", "HEAD")

        def coder(request, config):
            (self.repo / "marker").write_text("ok")
            (self.repo / "outside.txt").write_text("escape")
            self.git("add", "marker", "outside.txt")
            self.git("commit", "-qm", "Commit outside write_paths")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["marker", "outside.txt"],
                                 "commit_sha": self.git("rev-parse", "HEAD"), "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        with patch.object(spot, "run_checks", side_effect=AssertionError("must not call Spot")):
            rc, result = self.start_worker(
                coder, ["git diff --check"], "--max-retries", "0", "--stage", "slice", "--spot-checks", "normal",
            )
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["gate_summary"]["checks"]["repo_status"]["unexpected_paths"], ["outside.txt"])
        self.assertFalse(self.cloud.actions)
        self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())

    def test_gating_status_failure_does_not_send_unchecked_commit_to_spot(self):
        self.check_gating_does_not_send_unchecked_commit("repo_status_failed")

    def test_gating_rejects_spot_candidate_different_from_scope_check(self):
        self.check_gating_does_not_send_unchecked_commit("spot_candidate_changed")

    def check_gating_does_not_send_unchecked_commit(self, reason):
        from omb_runner.adapters import CliResult

        repo_status = integrations.repo_status
        candidate = None
        reads_after_worker = 0

        def status(*args, **kwargs):
            nonlocal reads_after_worker
            if candidate is not None:
                reads_after_worker += 1
                if reads_after_worker == 2:  # After the worker completion status read.
                    if reason == "repo_status_failed":
                        return 1, None, "status unavailable"
                    self.git("checkout", "-q", "--detach", self.sha)
                    try:
                        return repo_status(*args, **kwargs)
                    finally:
                        self.git("checkout", "-q", "--detach", candidate)
            return repo_status(*args, **kwargs)

        def coder(request, config):
            nonlocal candidate
            (self.repo / "outside.txt").write_text("outside scope\n")
            self.git("add", "outside.txt")
            self.git("commit", "-qm", "Commit outside write_paths")
            self.assertEqual(self.git("status", "--porcelain"), "")
            candidate = self.git("rev-parse", "HEAD")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["outside.txt"],
                                 "commit_sha": candidate, "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        with patch.object(integrations, "repo_status", side_effect=status):
            rc, result = self.start_worker(coder, [CHECK], "--max-retries", "0", "--spot-checks", "normal")
        self.assertEqual(rc, 1, result)
        self.assertIn(reason, {f["reason"] for f in result["gate_summary"]["failures"]})
        self.assertEqual(self.cloud.actions, [])
        self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())

    def test_clean_commit_accepts_abbreviated_head_through_local_gate(self):
        from omb_runner.adapters import CliResult

        def coder(request, config):
            (self.repo / "marker").write_text("changed\n")
            self.git("add", "marker")
            self.git("commit", "-qm", "Commit marker")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["marker"],
                                 "commit_sha": self.git("rev-parse", "--short", "HEAD"), "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        rc, result = self.start_worker(coder, ["true"], "--max-retries", "0", "--require-clean-commit")
        self.assertEqual(rc, 0, result)
        self.assertTrue(result["gate_summary"]["checks"]["clean_commit"]["passed"])
        self.assertEqual(result["gate_summary"]["checks"]["verify_files"]["result"]["revision"],
                         self.git("rev-parse", "HEAD"))

    def test_preview_expands_original_git_tree_despite_replacement_commit(self):
        original = self.repo / "scope/original.py"
        original.parent.mkdir()
        original.write_text("# original\n")
        self.git("add", "scope")
        self.git("commit", "-qm", "Original tree")
        head = self.git("rev-parse", "HEAD")
        self.git("rm", "-qr", "scope")
        (self.repo / "scope").write_text("replacement file\n")
        self.git("add", "scope")
        self.git("commit", "-qm", "Replacement tree")
        replacement = self.git("rev-parse", "HEAD")
        self.git("reset", "--hard", head)
        self.git("replace", head, replacement)

        verify_paths, error = state_machine._resolve_verify_files_paths(str(self.repo), self.sha, head, ["scope"], [])
        self.assertIsNone(error)
        self.assertEqual(verify_paths, ["scope/original.py"])
        paths, directories = state_machine._expand_write_scope_paths(str(self.repo), head, ["scope"])
        self.assertEqual(paths, ["scope/original.py"])
        self.assertEqual(directories, ["scope"])
        config = RunnerConfig.from_env(state_dir=self.state)
        rc, status, err = integrations.repo_status(config, str(self.repo), revision=head)
        self.assertEqual(rc, 0, err)
        self.assertFalse(status["result"]["dirty"])
        rc, _, err = integrations.verify_files(config, str(self.repo), head, verify_paths)
        self.assertEqual(rc, 0, err)
        self.assertTrue(snapshot.package(str(self.repo), head))

    def worker_result(self, changed_files, commit_sha):
        from omb_runner.adapters import CliResult

        return CliResult(status="ok", exit_code=0, session_id=None, stdout_log_path="", stderr_log_path="",
                         error_detail=None, retry_after_sec=None, structured_output={
                             "status": "completed", "changed_files": changed_files, "commit_sha": commit_sha,
                             "test_summary": "", "remaining_issues": [], "question": None,
                         })

    def test_spot_start_can_delete_the_last_tracked_file_in_write_directory(self):
        self.check_spot_start_can_delete_tracked_file("scope")

    def test_spot_start_can_delete_a_directly_declared_tracked_file(self):
        self.check_spot_start_can_delete_tracked_file("scope/old.py")

    def check_spot_start_can_delete_tracked_file(self, write_path):
        path = "scope/old.py"
        (self.repo / path).parent.mkdir()
        (self.repo / path).write_text("# removed by worker\n")
        self.git("add", path)
        self.git("commit", "-qm", "Seed scope")

        def coder(request, config):
            self.git("rm", path)
            self.git("commit", "-qm", "Remove obsolete scope")
            return self.worker_result([path], self.git("rev-parse", "HEAD"))

        rc, result = self.start_worker(
            coder, [CHECK], "--spot-checks", "normal", "--require-clean-commit", "--max-retries", "0",
            write_paths=[write_path],
        )
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["state"], "DONE")
        self.assertEqual(result["gate_summary"]["checks"]["verify_files"]["skipped"], "no_modified_regular_files")
        self.assertFalse((self.repo / "scope").exists())
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

    def test_spot_start_rejects_a_deleted_path_recreated_as_an_ignored_file(self):
        path = self.repo / "ignored"
        self.git("add", "-f", path.name)
        self.git("commit", "-qm", "Seed tracked file")

        def coder(request, config):
            self.git("rm", path.name)
            self.git("commit", "-qm", "Remove file")
            path.write_text("locally recreated\n")
            self.assertEqual(self.git("status", "--porcelain"), "")
            return self.worker_result([path.name], self.git("rev-parse", "HEAD"))

        rc, result = self.start_worker(
            coder, [CHECK], "--spot-checks", "normal", "--max-retries", "0", write_paths=[path.name],
        )
        self.assertEqual(rc, 1, result)
        self.assertIn("verify_files", [f["gate"] for f in result["gate_summary"]["failures"]])
        self.assert_no_spot_spend()

    def test_directory_scope_keeps_removed_links_and_submodules_for_verify_files(self):
        base = self.git("rev-parse", "HEAD")
        scope = self.repo / "scope"
        scope.mkdir()
        link = scope / "link"
        link.symlink_to("../check")
        self.git("add", "scope/link")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{base},scope/mod")
        self.git("commit", "-qm", "Add symlink and submodule")
        verify_rev = self.git("rev-parse", "HEAD")
        link.unlink()
        status = [{"status": "D", "path": "scope/link"}]

        paths, error = state_machine._resolve_verify_files_paths(
            str(self.repo), base, verify_rev, ["scope"], status,
        )
        self.assertIsNone(error)
        self.assertEqual(paths, ["scope/link", "scope/mod"])
        direct, error = state_machine._resolve_verify_files_paths(
            str(self.repo), base, verify_rev, ["scope/link", "scope/mod"], status,
        )
        self.assertIsNone(error)
        self.assertEqual(direct, ["scope/link", "scope/mod"])

    def test_directory_scope_keeps_deleted_path_below_symlink_parent_for_verify_files(self):
        parent = self.repo / "pkg/real/sub"
        parent.mkdir(parents=True)
        (parent / "file").write_text("tracked\n")
        self.git("add", "pkg")
        self.git("commit", "-qm", "Seed nested file")
        base = self.git("rev-parse", "HEAD")
        self.git("rm", "-q", "pkg/real/sub/file")
        self.git("commit", "-qm", "Delete nested file")
        verify_rev = self.git("rev-parse", "HEAD")
        target = self.home / "gone"
        target.mkdir()
        nested = self.repo / "pkg/real/sub"
        if nested.exists():
            shutil.rmtree(nested)
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.symlink_to(target)

        paths, error = state_machine._resolve_verify_files_paths(
            str(self.repo), base, verify_rev, ["pkg"], [],
        )
        self.assertIsNone(error)
        self.assertEqual(paths, ["pkg/real/sub/file"])
        direct, error = state_machine._resolve_verify_files_paths(
            str(self.repo), base, verify_rev, ["pkg/real/sub/file"], [],
        )
        self.assertIsNone(error)
        self.assertEqual(direct, ["pkg/real/sub/file"])

    def test_directory_write_scope_verifies_new_files_when_a_file_becomes_a_directory(self):
        original = self.repo / "scope" / "entry"
        original.parent.mkdir()
        original.write_text("old file\n")
        self.git("add", "scope")
        self.git("commit", "-qm", "Seed file in scope")

        def coder(request, config):
            original.unlink()
            original.mkdir()
            (original / "new.py").write_text("# replacement\n")
            self.git("add", "scope")
            self.git("commit", "-qm", "Replace file with a package")
            return self.worker_result(["scope/entry", "scope/entry/new.py"], self.git("rev-parse", "HEAD"))

        rc, result = self.start_worker(
            coder, [CHECK], "--spot-checks", "normal", "--max-retries", "0", write_paths=["scope"],
        )
        self.assertEqual(rc, 0, result)
        files = result["gate_summary"]["checks"]["verify_files"]["result"]["files"]
        self.assertEqual([file["path"] for file in files], ["scope/entry/new.py"])
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

    def test_directory_write_path_expands_preview_commit_instruction_and_verify_files(self):
        from omb_runner.adapters import CliResult
        from test_state_machine import _seed_readiness

        (self.repo / "runner/src/omb_runner").mkdir(parents=True)
        store_py = self.repo / "runner/src/omb_runner/store.py"
        store_py.write_text("# initial\n")
        (self.repo / ".omb-runner.json").write_text(json.dumps({
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "agy-neon-high",
                "stages": {
                    "slice": {
                        "test_commands": ["git diff --check"],
                        "rules": [{
                            "name": "runner store rule",
                            "when_paths": ["runner/src/omb_runner/store.py"],
                            "test_commands": [CHECK, OTHER],
                        }],
                    },
                    "pr": {"test_commands": ["git diff --check"]},
                    "merge": {"test_commands": ["git diff --check"]},
                },
            }
        }))
        self.settings["local_commands"] = ["git diff --check"]
        self.write("spot.json", self.settings)
        self.git("add", ".")
        self.git("commit", "-qm", "Add directory and policy")
        self.sha = self.git("rev-parse", "HEAD")

        task = dict(task_id="T1", title="Edit runner", goal="Update store",
                    acceptance=["Updated"], write_paths=["runner"], read_paths=[],
                    resources=[], required_tools=["repository", "shell"], environment="local",
                    role="worker", requested_profile="agy-neon-high",
                    depends_on=[], verification=["git diff --check"])
        plan = self.home / "plan-dir.json"
        plan.write_text(json.dumps(dict(schema_version=1, plan_id="dir-test", project_root=str(self.repo),
                                        goal="Test dir scope", tasks=[task])))
        readiness = _seed_readiness(self.home, ["agy-neon-high"], now=1000)

        out_preview = io.StringIO()
        with redirect_stdout(out_preview):
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--stage", "slice", "--preview-policy", "--spot-checks", "normal",
            ], now_fn=lambda: 1000)
        self.assertEqual(rc, 0)
        preview = json.loads(out_preview.getvalue())
        self.assertIn(CHECK, preview["verification_plan"]["test_commands"])
        self.assertIn(OTHER, preview["verification_plan"]["test_commands"])
        self.assertEqual(preview["spot_preview"]["status"], "preview")
        self.assertEqual(
            [c["target"] for c in preview["spot_preview"]["commands"]],
            ["local", "spot", "spot"],
        )

        prompts = []
        vf_calls = []
        real_vf = state_machine.integrations.verify_files

        def spy_vf(config, repo_root, revision, paths):
            vf_calls.append((list(paths), self.cloud.actions.count((C, "create"))))
            return real_vf(config, repo_root, revision, paths)

        def coder(request, config):
            prompts.append(request.prompt)
            store_py.write_text("# updated\n")
            self.git("add", "runner/src/omb_runner/store.py")
            self.git("commit", "-qm", "Update store")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed",
                                 "changed_files": ["runner/src/omb_runner/store.py"],
                                 "commit_sha": self.git("rev-parse", "HEAD"), "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        out_run = io.StringIO()
        with (redirect_stdout(out_run),
              patch.object(state_machine, "run_cli", side_effect=coder),
              patch.object(state_machine.integrations, "verify_files", side_effect=spy_vf)):
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--readiness", str(readiness), "--selector-state", str(self.home / "selector.sqlite3"),
                "--stage", "slice", "--authorize", "--run-id", "dirrun", "--spot-checks", "normal",
            ], now_fn=lambda: 1000)
        done = json.loads(out_run.getvalue())
        self.assertEqual(rc, 0, done)
        self.assertEqual(done["state"], "DONE")
        self.assertIn("커밋 필수 규칙(require_clean_commit)", prompts[0])
        self.assertEqual(vf_calls, [
            (["runner/src/omb_runner/store.py"], 0), (["runner/src/omb_runner/store.py"], 1),
        ])

    def test_root_write_path_expands_tracked_files_for_preview_and_verify_files(self):
        from omb_runner.adapters import CliResult
        from test_state_machine import _seed_readiness

        (self.repo / "runner").mkdir()
        seed_py = self.repo / "runner/seed.py"
        seed_py.write_text("# initial\n")
        (self.repo / ".omb-runner.json").write_text(json.dumps({
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "agy-neon-high",
                "stages": {
                    "slice": {
                        "test_commands": ["git diff --check"],
                        "rules": [{
                            "name": "seed rule",
                            "when_paths": ["runner/seed.py"],
                            "test_commands": [CHECK, OTHER],
                        }],
                    },
                    "pr": {"test_commands": ["git diff --check"]},
                    "merge": {"test_commands": ["git diff --check"]},
                },
            }
        }))
        self.settings["local_commands"] = ["git diff --check"]
        self.write("spot.json", self.settings)
        self.git("add", ".")
        self.git("commit", "-qm", "Add root scope fixture")
        self.sha = self.git("rev-parse", "HEAD")

        task = dict(task_id="T1", title="Edit runner", goal="Update seed",
                    acceptance=["Updated"], write_paths=["."], read_paths=[],
                    resources=[], required_tools=["repository", "shell"], environment="local",
                    role="worker", requested_profile="agy-neon-high",
                    depends_on=[], verification=["git diff --check"])
        plan = self.home / "plan-root.json"
        plan.write_text(json.dumps(dict(schema_version=1, plan_id="root-test", project_root=str(self.repo),
                                        goal="Test root scope", tasks=[task])))
        readiness = _seed_readiness(self.home, ["agy-neon-high"], now=1000)

        out_preview = io.StringIO()
        with redirect_stdout(out_preview):
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--stage", "slice", "--preview-policy", "--spot-checks", "normal",
            ], now_fn=lambda: 1000)
        self.assertEqual(rc, 0)
        preview = json.loads(out_preview.getvalue())
        self.assertIn(CHECK, preview["verification_plan"]["test_commands"])
        self.assertIn(OTHER, preview["verification_plan"]["test_commands"])
        self.assertEqual(preview["spot_preview"]["status"], "preview")

        prompts = []
        vf_calls = []
        real_vf = state_machine.integrations.verify_files

        def spy_vf(config, repo_root, revision, paths):
            vf_calls.append((list(paths), self.cloud.actions.count((C, "create"))))
            return real_vf(config, repo_root, revision, paths)

        def coder(request, config):
            prompts.append(request.prompt)
            seed_py.write_text("# updated\n")
            self.git("add", "runner/seed.py")
            self.git("commit", "-qm", "Update seed")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["runner/seed.py"],
                                 "commit_sha": self.git("rev-parse", "HEAD"), "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        out_run = io.StringIO()
        with (redirect_stdout(out_run),
              patch.object(state_machine, "run_cli", side_effect=coder),
              patch.object(state_machine.integrations, "verify_files", side_effect=spy_vf)):
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--readiness", str(readiness), "--selector-state", str(self.home / "selector.sqlite3"),
                "--stage", "slice", "--authorize", "--run-id", "rootrun", "--spot-checks", "normal",
            ], now_fn=lambda: 1000)
        done = json.loads(out_run.getvalue())
        self.assertEqual(rc, 0, done)
        self.assertEqual(done["state"], "DONE")
        self.assertIn("커밋 필수 규칙(require_clean_commit)", prompts[0])
        self.assertEqual(vf_calls, [(["runner/seed.py"], 0), (["runner/seed.py"], 1)])

    def test_clean_commit_rejects_reported_base_sha_when_verify_file_list_is_empty(self):
        from omb_runner.adapters import CliResult
        from test_state_machine import _seed_readiness

        (self.repo / "runner").mkdir()
        seed_py = self.repo / "runner/seed.py"
        seed_py.write_text("# initial\n")
        self.git("add", "runner/seed.py")
        self.git("commit", "-qm", "Add runner seed")
        base_sha = self.git("rev-parse", "HEAD")
        task = dict(task_id="T1", title="Edit runner", goal="Update seed",
                    acceptance=["Updated"], write_paths=["runner"], read_paths=[],
                    resources=[], required_tools=["repository", "shell"], environment="local",
                    role="worker", requested_profile="agy-neon-high",
                    depends_on=[], verification=["true"])
        plan = self.home / "plan-revision.json"
        plan.write_text(json.dumps(dict(schema_version=1, plan_id="revision-test", project_root=str(self.repo),
                                        goal="Test reported revision", tasks=[task])))
        readiness = _seed_readiness(self.home, ["agy-neon-high"], now=1000)

        def coder(request, config):
            seed_py.write_text("# changed\n")
            self.git("add", "runner/seed.py")
            self.git("commit", "-qm", "Change seed")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["runner/seed.py"],
                                 "commit_sha": base_sha, "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        out = io.StringIO()
        with redirect_stdout(out), patch.object(state_machine, "run_cli", side_effect=coder):
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--readiness", str(readiness), "--selector-state", str(self.home / "selector.sqlite3"),
                "--require-clean-commit", "--authorize", "--max-retries", "0", "--run-id", "revision-mismatch",
            ], now_fn=lambda: 1000)
        result = json.loads(out.getvalue())
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        reasons = {f.get("reason") for f in result["gate_summary"]["failures"] if f.get("gate") == "clean_commit"}
        self.assertIn("commit_sha_mismatch_head", reasons)
        self.assertFalse(result["gate_summary"]["checks"]["clean_commit"]["passed"])

    def test_new_file_under_directory_write_path_gets_commit_instruction_before_spot_planning(self):
        self.check_new_file_policy("notes", "notes/new.py", "notes/new.py", existing="notes/existing.txt")

    def test_empty_directory_scope_plans_wildcard_rule_before_spot_worker(self):
        (self.repo / "notes").mkdir()
        self.check_new_file_policy("notes", "notes/new.py", "**/notes/")

    def test_tracked_file_replaced_by_directory_plans_rule_before_spot_worker(self):
        file = self.repo / "notes"
        file.write_text("tracked file\n")
        self.git("add", "notes")
        self.git("commit", "-qm", "Track notes as file")
        self.check_new_file_policy("notes", "notes/new.py", "notes/new.py", replace_file=True)

    def test_missing_directory_scope_plans_nested_wildcard_rule_before_spot_worker(self):
        self.check_new_file_policy("runner/new", "runner/new/spot/new.py", "runner/**/spot/")

    def test_non_spot_worker_skips_potential_policy_ls_tree_calls(self):
        from omb_runner.adapters import CliResult
        from test_state_machine import _seed_readiness

        (self.repo / "scope.py").write_text("# initial\n")
        (self.repo / ".omb-runner.json").write_text(json.dumps({
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "agy-neon-high",
                "stages": {
                    "slice": {"test_commands": ["git diff --check"]},
                    "pr": {"test_commands": ["git diff --check"]},
                    "merge": {"test_commands": ["git diff --check"]},
                },
            }
        }))
        self.git("add", ".")
        self.git("commit", "-qm", "Add non-spot fixture")
        self.sha = self.git("rev-parse", "HEAD")
        task = dict(task_id="T1", title="Edit scope", goal="Update scope",
                    acceptance=["Updated"], write_paths=["scope.py"], read_paths=[],
                    resources=[], required_tools=["repository", "shell"], environment="local",
                    role="worker", requested_profile="agy-neon-high",
                    depends_on=[], verification=["git diff --check"])
        plan = self.home / "plan-nonspot.json"
        plan.write_text(json.dumps(dict(schema_version=1, plan_id="nonspot-test", project_root=str(self.repo),
                                        goal="Test no spot ls-tree", tasks=[task])))
        readiness = _seed_readiness(self.home, ["agy-neon-high"], now=1000)

        def coder(request, config):
            (self.repo / "scope.py").write_text("# updated\n")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["scope.py"],
                                 "commit_sha": None, "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        out = io.StringIO()
        with (redirect_stdout(out),
              patch.object(state_machine, "run_cli", side_effect=coder),
              patch.object(state_machine, "_potential_policy_commands",
                           side_effect=AssertionError("unexpected _potential_policy_commands call"))):
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--readiness", str(readiness), "--selector-state", str(self.home / "selector.sqlite3"),
                "--stage", "slice", "--authorize", "--run-id", "nonspotrun",
            ], now_fn=lambda: 1000)
        done = json.loads(out.getvalue())
        self.assertEqual(rc, 0, done)
        self.assertEqual(done["state"], "DONE")

    def check_new_file_policy(self, scope, new_path, pattern, *, existing=None, replace_file=False):
        from omb_runner.adapters import CliResult
        from test_state_machine import _seed_readiness

        if existing:
            file = self.repo / existing
            file.parent.mkdir(parents=True)
            file.write_text("existing\n")
        (self.repo / ".omb-runner.json").write_text(json.dumps({
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "agy-neon-high",
                "stages": {
                    "slice": {
                        "test_commands": ["git diff --check"],
                        "rules": [{
                            "name": "new notes rule",
                            "when_paths": [pattern],
                            "test_commands": [CHECK],
                        }, {
                            "name": "unrelated rule",
                            "when_paths": ["unrelated/**/nested/"],
                            "test_commands": [OTHER],
                        }],
                    },
                    "pr": {"test_commands": ["git diff --check"]},
                    "merge": {"test_commands": ["git diff --check"]},
                },
            }
        }))
        self.settings["local_commands"] = ["git diff --check"]
        self.write("spot.json", self.settings)
        self.git("add", ".")
        self.git("commit", "-qm", "Add new-file policy fixture")
        self.sha = self.git("rev-parse", "HEAD")
        task = dict(task_id="T1", title="Add note", goal="Add new file",
                    acceptance=["Added"], write_paths=[scope], read_paths=[],
                    resources=[], required_tools=["repository", "shell"], environment="local",
                    role="worker", requested_profile="agy-neon-high",
                    depends_on=[], verification=["git diff --check"])
        plan = self.home / "plan-newfile.json"
        plan.write_text(json.dumps(dict(schema_version=1, plan_id="newfile-test", project_root=str(self.repo),
                                        goal="Test new file rule", tasks=[task])))
        readiness = _seed_readiness(self.home, ["agy-neon-high"], now=1000)
        prompts = []
        preview_rc, preview = self.command("start", "--plan", str(plan), "--task-id", "T1",
                                           "--stage", "slice", "--preview-policy", "--spot-checks", "normal")
        self.assertEqual(preview_rc, 0, preview)

        def coder(request, config):
            prompts.append(request.prompt)
            if replace_file:
                self.git("rm", "-q", scope)
            file = self.repo / new_path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("# added\n")
            self.git("add", new_path)
            self.git("commit", "-qm", "Add new notes file")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": [new_path],
                                 "commit_sha": self.git("rev-parse", "HEAD"), "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        out = io.StringIO()
        with redirect_stdout(out), patch.object(state_machine, "run_cli", side_effect=coder):
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--readiness", str(readiness), "--selector-state", str(self.home / "selector.sqlite3"),
                "--stage", "slice", "--authorize", "--run-id", "newfilerun", "--spot-checks", "normal",
            ], now_fn=lambda: 1000)
        done = json.loads(out.getvalue())
        self.assertEqual(rc, 0, done)
        self.assertEqual(done["state"], "DONE")
        self.assertIn("커밋 필수 규칙(require_clean_commit)", prompts[0])
        self.assertEqual(self.cloud.checks, [(C, CHECK)])
        self.assertEqual(preview["verification_plan"]["matched_rules"], ["new notes rule"])
        self.assertEqual(preview["verification_plan"]["test_commands"], ["git diff --check", CHECK])

    def test_standard_batch_shares_one_deadline_across_start_ready_handshake_check_and_finish(self):
        cfg = policy.Policy.read(str(self.repo))
        duration = spot._duration(1, 10)  # 490s
        clock = [1000.0]
        timeouts = {}

        def fake_monotonic():
            return clock[0]

        class FakeTransport:
            def __init__(self):
                self.stderr = bytearray()

            def transfer(self, data, deadline, *, count=None):
                if count == len(gce.BATCH_READY):
                    timeouts["handshake"] = deadline - clock[0]
                    clock[0] += 50.0
                    return gce.BATCH_READY
                if count == 4:
                    timeouts["check_hdr"] = deadline - clock[0]
                    clock[0] += 80.0
                    return (1).to_bytes(4, "big")
                return b"x"

            def finish(self, deadline, data=b""):
                timeouts["finish"] = deadline - clock[0]
                return subprocess.CompletedProcess([], 0, b"", b"")

        @contextmanager
        def fake_connect(_argv):
            yield FakeTransport()

        def fake_call(argv, *, timeout, data=b""):
            if argv[0] == "gcloud" and argv[3] == "describe":
                timeouts["describe"] = timeout
                clock[0] += 10.0
                vm = {"name": cfg.standard, "zone": B, "machineType": gce.MACHINE_TYPE,
                      "id": cfg.standard_id, "status": "TERMINATED", "scheduling": {},
                      "networkInterfaces": [{"accessConfigs": [{"natIP": "127.0.0.1"}]}]}
                return subprocess.CompletedProcess(argv, 0, json.dumps(vm).encode(), b"")
            if argv[0] == "gcloud" and argv[3] == "start":
                timeouts["start"] = timeout
                clock[0] += 120.0
                return subprocess.CompletedProcess(argv, 0, b"null", b"")
            if argv[0] == "ssh" and argv[-1] == "true":
                timeouts["probe"] = timeout
                clock[0] += 15.0
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            raise AssertionError(argv)

        # After describe(10)+start(120)+ready-describe(10)+probe(15)+handshake(50)+check(80),
        # remaining budget must be strictly bounded by 490 - elapsed!
        def fake_call_running(argv, *, timeout, data=b""):
            if argv[0] == "gcloud" and argv[3] == "describe":
                status = "TERMINATED" if "start" not in timeouts else "RUNNING"
                if status == "RUNNING":
                    timeouts["ready_describe"] = timeout
                    clock[0] += 160.0
                else:
                    timeouts["describe"] = timeout
                    clock[0] += 10.0
                vm = {"name": cfg.standard, "zone": B, "machineType": gce.MACHINE_TYPE,
                      "id": cfg.standard_id, "status": status, "scheduling": {},
                      "networkInterfaces": [{"accessConfigs": [{"natIP": "127.0.0.1"}]}]}
                return subprocess.CompletedProcess(argv, 0, json.dumps(vm).encode(), b"")
            return fake_call(argv, timeout=timeout, data=data)

        worker = gce.Worker(cfg, B)
        batch_deadline = clock[0] + duration
        with (patch.object(gce, "_call", fake_call_running),
              patch.object(gce, "_connect", fake_connect),
              patch.object(gce.time, "monotonic", fake_monotonic)):
            with worker.open(duration, 10, deadline=batch_deadline):
                self.assertEqual(timeouts["describe"], 30)
                self.assertEqual(timeouts["start"], 120)
                self.assertEqual(timeouts["ready_describe"], 30)
                # 10 + 120 + 160 = 290s elapsed, 200s left; probe cap is 15s
                self.assertEqual(timeouts["probe"], 15)
                # 305s elapsed -> 185s left; handshake cap is 120s
                self.assertEqual(timeouts["handshake"], 120)
                # After handshake (+50s -> 355s elapsed), 135s left -> check cap is 130s
                with self.assertRaises(spot.Unavailable):
                    worker.check(CHECK, b"data", {}, 10, "a1", deadline=batch_deadline)
                self.assertLessEqual(timeouts["check_hdr"], min(130.0, duration - 355.0))
                # After check (+80s -> 435s elapsed), finish gets <= 55s (NOT 120s!)
            self.assertLessEqual(timeouts["finish"], duration - 435.0)

        # Past deadline must fail immediately instead of granting another timeout window.
        clock[0] = batch_deadline
        with (patch.object(gce, "_call", fake_call_running),
              patch.object(gce.time, "monotonic", fake_monotonic)):
            with self.assertRaisesRegex(spot.Unavailable, "deadline exceeded"):
                with worker.open(duration, 10, deadline=batch_deadline):
                    pass

    def test_explicit_create_rejection_settles_zero_while_uncertain_keeps_hold(self):
        cfg = policy.Policy.read(str(self.repo))
        self.cloud.fail[C, "create"] = "permission denied sensitive diagnostics"
        with self.assertRaises(gce.CreateRejected) as error:
            self.batch(CHECK)
        self.assertNotIn("sensitive", str(error.exception))
        with closing(sqlite3.connect(cfg.ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertEqual((cost, settled), (0, 1))

        # Uncertain create failure (timeout / 503) must keep the hold unsettled.
        cfg.ledger.unlink()
        self.cloud.fail[C, "create"] = "503 Service Unavailable"
        with self.assertRaises(spot.Unavailable) as unc:
            self.batch(CHECK)
        self.assertNotIsInstance(unc.exception, gce.CreateRejected)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertGreater(cost, 0)
        self.assertEqual(settled, 0)

    def test_create_and_start_operation_permission_errors_keep_hold(self):
        cfg = policy.Policy.read(str(self.repo))
        operation_error = (
            "ERROR: (gcloud.compute.instances.create) Could not fetch resource: "
            f"- Required 'compute.zoneOperations.get' permission for "
            f"'projects/test-01/zones/{C}/operations/operation-1'"
        )
        self.cloud.fail[C, "create"] = operation_error
        with self.assertRaises(spot.Unavailable) as create_error:
            self.batch(CHECK)
        self.assertNotIsInstance(create_error.exception, gce.CreateRejected)
        self.assertEqual(self.cloud.actions, [(C, "create")])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertGreater(cost, 0)
        self.assertEqual(settled, 0)

        cfg.ledger.unlink()
        self.cloud.actions.clear()
        self.cloud.checks.clear()
        self.cloud.fail = {
            (C, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED",
            (A, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED",
            (B, "start"): (
                "ERROR: (gcloud.compute.instances.start) Could not fetch resource: "
                f"- Required 'compute.zoneOperations.get' permission for "
                f"'projects/test-01/zones/{B}/operations/operation-2'"
            ),
        }
        self.cloud.stopped = True
        with self.assertRaises(spot.Unavailable) as start_error:
            self.batch(CHECK)
        self.assertNotIsInstance(start_error.exception, gce.CreateRejected)
        self.assertEqual(self.cloud.actions[:3], [(C, "create"), (A, "create"), (B, "describe")])
        self.assertIn((B, "start"), self.cloud.actions)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertGreater(cost, 0)
        self.assertEqual(settled, 0)

        # An explicit start request rejection still settles as zero cost.
        cfg.ledger.unlink()
        self.cloud.actions.clear()
        self.cloud.checks.clear()
        self.cloud.fail[B, "start"] = f"Required 'compute.instances.start' permission in {B}"
        with self.assertRaises(gce.CreateRejected):
            self.batch(CHECK)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertEqual((cost, settled), (0, 1))

    def test_post_mutation_instance_get_permission_errors_keep_hold(self):
        cfg = policy.Policy.read(str(self.repo))
        self.cloud.fail[C, "create"] = (
            "ERROR: (gcloud.compute.instances.create) Could not fetch resource: "
            f"- Required 'compute.instances.get' permission for "
            f"'projects/test-01/zones/{C}/instances/omb-spot-{'a' * 32}'"
        )
        with self.assertRaises(spot.Unavailable) as create_error:
            self.batch(CHECK)
        self.assertNotIsInstance(create_error.exception, gce.CreateRejected)
        self.assertEqual(self.cloud.actions, [(C, "create")])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertGreater(cost, 0)
        self.assertEqual(settled, 0)

        cfg.ledger.unlink()
        self.cloud.actions.clear()
        self.cloud.checks.clear()
        self.cloud.fail = {
            (C, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED",
            (A, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED",
            (B, "start"): (
                "ERROR: (gcloud.compute.instances.start) Could not fetch resource: "
                f"- Required 'compute.instances.get' permission for "
                f"'projects/test-01/zones/{B}/instances/fallback'"
            ),
        }
        self.cloud.stopped = True
        with self.assertRaises(spot.Unavailable) as start_error:
            self.batch(CHECK)
        self.assertNotIsInstance(start_error.exception, gce.CreateRejected)
        self.assertIn((B, "start"), self.cloud.actions)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            cost, settled = db.execute("SELECT amount, settled FROM charges").fetchone()
        self.assertGreater(cost, 0)
        self.assertEqual(settled, 0)

    def test_wrong_fallback_id_before_start_settles_unused_reservation(self):
        self.cloud.fail = {(z, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED" for z in (C, A)}
        self.cloud.standard_id = "999999"
        with self.assertRaisesRegex(spot.Unavailable, "identity"):
            self.batch(CHECK)
        self.assertEqual(self.cloud.actions, [(C, "create"), (A, "create"), (B, "describe")])
        with closing(sqlite3.connect(policy.Policy.read(str(self.repo)).ledger)) as db:
            self.assertEqual(db.execute("SELECT amount, settled FROM charges").fetchall(), [(0, 1)])

    def test_fallback_start_targets_pinned_id_not_replacement_name(self):
        self.cloud.fail = {(z, "create"): "ZONE_RESOURCE_POOL_EXHAUSTED" for z in (C, A)}
        self.cloud.stopped = True
        base_call = self.cloud
        replaced = False

        def swap_after_describe(argv, *, timeout, data=b""):
            nonlocal replaced
            result = base_call(argv, timeout=timeout, data=data)
            if argv[0] == "gcloud" and argv[3] == "describe" and argv[4] == "fallback" and not replaced:
                replaced = True
                self.cloud.standard_id = "999999"
            return result

        with patch.object(gce, "_call", side_effect=swap_after_describe):
            with self.assertRaises(spot.Unavailable):
                self.batch(CHECK)
        starts = [r for r in self.cloud.requests if r[0] == "gcloud" and r[3] == "start"]
        self.assertTrue(starts)
        self.assertEqual(starts[0][4], "103")
        self.assertTrue(self.cloud.stopped)
        self.assertEqual(self.cloud.checks, [])
        with closing(sqlite3.connect(policy.Policy.read(str(self.repo)).ledger)) as db:
            self.assertEqual(db.execute("SELECT amount, settled FROM charges").fetchall(), [(0, 1)])

    def test_spot_delete_targets_pinned_id_when_same_name_vm_replaced(self):
        base_call = self.cloud
        replaced = False

        def swap_before_cleanup_delete(argv, *, timeout, data=b""):
            nonlocal replaced
            result = base_call(argv, timeout=timeout, data=data)
            if (argv[0] == "gcloud" and argv[3] == "describe" and argv[4].startswith("omb-spot-")
                    and self.cloud.checks and not replaced):
                replaced = True
                self.cloud.ids[C] = "202"
            return result

        with patch.object(gce, "_call", side_effect=swap_before_cleanup_delete), self.assertRaises(spot.Unavailable):
            self.batch(CHECK)
        deletes = [r for r in self.cloud.requests if r[0] == "gcloud" and r[3] == "delete"]
        self.assertEqual([r[4] for r in deletes], ["101"])
        self.assertEqual(self.cloud.ids[C], "202")
        cfg = policy.Policy.read(str(self.repo))
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT settled FROM charges").fetchall(), [(0,)])

    def test_explicit_create_rejection_records_order_and_zero_cost(self):
        cfg = self.enable_reuse()
        self.cloud.fail[C, "create"] = "permission denied"
        with self.assertRaises(gce.CreateRejected):
            self.batch(CHECK)
        self.assertEqual(self.cloud.actions, [(C, "create")])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            rows = db.execute("SELECT amount, settled FROM charges").fetchall()
        self.assertEqual(rows, [(0, 1)])

    def test_preopen_warm_cleanup_failure_keeps_hold(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK)
        self.cloud.actions.clear()
        calls = 0

        def lose_before_open(_duration):
            nonlocal calls
            calls += 1
            return calls <= 2  # pass pre-claim checks, fail at the first route check after claim

        self.cloud.fail[C, "delete"] = "delete timeout"
        with patch("time.time", return_value=1010):
            with self.assertRaisesRegex(spot.Unavailable, "delete"):
                spot.run_checks(self.run_info, self.ctx, [OTHER], self.paths[:1], {}, 10, guard=lose_before_open)
        self.assertEqual(self.cloud.actions[:2], [(C, "describe"), (C, "delete")])
        self.assertNotIn((C, "create"), self.cloud.actions)
        self.assertNotIn((A, "create"), self.cloud.actions)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)
            rows = db.execute("SELECT amount, settled FROM charges ORDER BY rowid").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1][1], 0)
        self.assertGreater(rows[-1][0], 0)

    def test_standard_guest_terminates_group_on_controller_eof_after_stdout_closes(self):
        locks = self.home / "Developer/agent_machinery/runner/state/locks"
        locks.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = locks / "run-slot-0.lock"
        pidfile = self.home / "child.pid"
        data = snapshot.package(str(self.repo), self.sha)
        # Close stdout in both parent shell and background child, keeping both alive.
        py_code = f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
        script = f"exec 1>&- 2>&-\n{shlex.quote(sys.executable)} -c {shlex.quote(py_code)} &\nwait\n"
        request = {
            "id": "eof-after-stdout", "command": script, "timeout": 20, "env": {},
            "standard": True, "snapshot": __import__("hashlib").sha256(data).hexdigest(),
        }
        entry = f"execute_batch(wait_group, terminate_process_group, open_lock_file, {len(data)}, 30)"
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", gce._guest_program(entry)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            self.assertEqual(proc.stdout.read(len(gce.BATCH_READY)), gce.BATCH_READY)
            proc.stdin.write(json.dumps(request).encode() + b"\n" + data)
            proc.stdin.flush()
            deadline = time.monotonic() + 5
            while not pidfile.exists() or not pidfile.read_text().strip():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            child_pid = int(pidfile.read_text().strip())
            # Give shell time to have closed stdout and stay waiting on child.
            time.sleep(0.15)
            start = time.monotonic()
            proc.stdin.close()
            proc.wait(timeout=5)
            self.assertLess(time.monotonic() - start, 5)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
            with lock.open("rb") as stream:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

    def test_macos_spot_run_renews_worker_and_verifier_leases_without_vm_capacity(self):
        from omb_runner.adapters import CliResult
        from test_state_machine import _seed_readiness

        env = dict(os.environ)
        env.pop("OMB_VM_CAPACITY", None)
        renew_results = []
        verifier_guards = []

        def coder(request, config):
            self.assertIsNotNone(request.renew_leases)
            renew_results.append(request.renew_leases(120))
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

        def verifier(request, config):
            verifier_guards.append(config.verifier_lease_guard)
            self.assertIsNotNone(config.verifier_lease_guard)
            self.assertTrue(config.verifier_lease_guard(120))
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "role": "code-reviewer", "verdict": "pass", "findings": [],
                                 "checked_sha": self.git("rev-parse", "HEAD"), "evidence": ["ok"],
                                 "unverified_items": [], "next_action": None,
                             })

        def dispatch(request, config):
            return coder(request, config) if request.step_name == "exec" else verifier(request, config)

        task = dict(task_id="T1", title="Add file", goal="Create marker",
                    acceptance=["Marker exists"], write_paths=["marker"], read_paths=[],
                    resources=[], required_tools=["repository", "shell"], environment="local",
                    role="worker", requested_profile="agy-neon-high",
                    depends_on=[], verification=[CHECK])
        plan = self.home / "plan-lease.json"
        plan.write_text(json.dumps(dict(schema_version=1, plan_id="lease-test", project_root=str(self.repo),
                                        goal="Test lease renewal", tasks=[task])))
        readiness = _seed_readiness(self.home, ["agy-neon-high"], now=1000)
        out = io.StringIO()
        with (patch.dict(os.environ, env, clear=True),
              redirect_stdout(out),
              patch.object(state_machine, "run_cli", side_effect=dispatch)):
            rc = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--readiness", str(readiness), "--selector-state", str(self.home / "selector.sqlite3"),
                "--verify-role", "code-reviewer", "--authorize", "--run-id", "leaserun",
                "--spot-checks", "normal",
            ], now_fn=lambda: 1000)
        done = json.loads(out.getvalue())
        self.assertEqual(rc, 0, done)
        self.assertEqual(renew_results, [True])
        self.assertEqual(len(verifier_guards), 1)

        # Non-Spot macOS runs must keep renew_leases / verifier_lease_guard disabled.
        seen_non_spot = []
        def non_spot_coder(request, config):
            seen_non_spot.append(request.renew_leases)
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["marker"],
                                 "commit_sha": None, "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })
        task["verification"] = ["true"]
        plan.write_text(json.dumps(dict(schema_version=1, plan_id="lease-test-2", project_root=str(self.repo),
                                        goal="Test non-spot lease", tasks=[task])))
        out2 = io.StringIO()
        with (patch.dict(os.environ, env, clear=True),
              redirect_stdout(out2),
              patch.object(state_machine, "run_cli", side_effect=non_spot_coder)):
            rc2 = cli.main([
                "--state-dir", str(self.state), "start", "--plan", str(plan), "--task-id", "T1",
                "--readiness", str(readiness), "--selector-state", str(self.home / "selector.sqlite3"),
                "--authorize", "--run-id", "nonspotrun",
            ], now_fn=lambda: 1000)
        self.assertEqual(rc2, 0, out2.getvalue())
        self.assertEqual(seen_non_spot, [None])

    def start_dirty_worker(self, commands, *args):
        from omb_runner.adapters import CliResult

        prompts = []

        def coder(request, config):
            self.assertEqual(request.step_name, "exec")
            prompts.append(request.prompt)
            (self.repo / "marker").write_text("uncommitted")
            return CliResult(status="ok", exit_code=0, session_id=None,
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None, structured_output={
                                 "status": "completed", "changed_files": ["marker"],
                                 "commit_sha": None, "test_summary": "",
                                 "remaining_issues": [], "question": None,
                             })

        rc, result = self.start_worker(coder, commands, "--max-retries", "0", *args)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.sha)
        self.assertEqual(self.git("status", "--porcelain"), "?? marker")
        self.assertFalse(self.cloud.actions)
        return rc, result, prompts[0]

    def test_paid_start_requires_clean_commit_before_dispatch_and_cannot_spend_dirty(self):
        rc, result, prompt = self.start_dirty_worker([CHECK], "--spot-checks", "normal")
        self.assertIn("커밋 필수 규칙(require_clean_commit)", prompt)
        self.assertEqual(rc, 1, result)
        self.assertIn("working_tree_dirty", [f["reason"] for f in result["gate_summary"]["failures"]
                                            if f["gate"] == "clean_commit"])
        self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())

    def assert_no_spot_spend(self):
        self.assertEqual(self.cloud.actions, [])
        self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())

    def test_spot_preflight_blocks_clean_checkout_without_new_commit(self):
        rc, result = self.start_worker(
            lambda request, config: self.worker_result([], None), [CHECK], "--spot-checks", "normal",
            "--require-clean-commit", "--verify-role", "code-reviewer", "--max-retries", "0",
        )
        self.assertEqual(rc, 1, result)
        self.assertIn("no_new_commit_created", [f["reason"] for f in result["gate_summary"]["failures"]
                                              if f["gate"] == "clean_commit"])
        self.assert_no_spot_spend()

    def test_implicit_spot_commit_gate_rejects_base_sha_with_empty_directory_diff(self):
        self.check_spot_base_sha_mismatch()

    def test_implicit_spot_preflight_rejects_base_sha_with_empty_directory_diff(self):
        self.check_spot_base_sha_mismatch("--verify-role", "code-reviewer")

    def check_spot_base_sha_mismatch(self, *args):
        (self.repo / "scope").mkdir()
        (self.repo / "scope/seed").touch()
        self.git("add", "scope/seed")
        self.git("commit", "-qm", "Seed scope")
        base = self.git("rev-parse", "HEAD")

        def coder(request, config):
            self.git("commit", "--allow-empty", "-qm", "Create a new candidate")
            return self.worker_result([], base)

        rc, result = self.start_worker(
            coder, [CHECK], "--spot-checks", "normal", "--max-retries", "0", *args, write_paths=["scope"],
        )
        self.assertEqual(rc, 1, result)
        self.assertIn("commit_sha_mismatch_head", [f["reason"] for f in result["gate_summary"]["failures"]
                                                 if f["gate"] == "clean_commit"])
        self.assert_no_spot_spend()

    def check_spot_verify_files_failure(self, *args):
        def coder(request, config):
            (self.repo / "marker").touch()
            self.git("add", "marker")
            self.git("commit", "-qm", "Add marker")
            return self.worker_result(["marker"], self.git("rev-parse", "HEAD"))

        rc, result = self.start_worker(
            coder, [CHECK], "--spot-checks", "normal", "--require-clean-commit", "--max-retries", "0", *args,
            write_paths=["marker", "missing"],
        )
        self.assertEqual(rc, 1, result)
        self.assertIn("verify_files", [f["gate"] for f in result["gate_summary"]["failures"]])
        self.assert_no_spot_spend()

    def test_spot_gating_blocks_verify_files_failure_before_reserving(self):
        self.check_spot_verify_files_failure()

    def test_spot_preflight_blocks_verify_files_failure_before_reserving(self):
        self.check_spot_verify_files_failure("--verify-role", "code-reviewer")

    def test_dirty_spot_preflight_enters_fix_loop_before_reserving(self):
        (self.repo / ".omb-runner.json").write_text(json.dumps({
            "verification_policy": {
                "version": 1, "merge_review_profile": "codex-sol",
                "stages": {"slice": {}, "pr": {}, "merge": {"test_commands": ["true"]}},
            },
        }))
        self.git("add", ".omb-runner.json")
        self.git("commit", "-qm", "Enable verification preflight")

        def coder(request, config):
            self.assert_no_spot_spend()
            marker = self.repo / "marker"
            if not marker.exists():
                marker.write_text("work awaiting a commit")
                return self.worker_result(["marker"], None)
            self.assertIn("working_tree_dirty", request.prompt)
            self.git("add", "marker")
            self.git("commit", "-qm", "Commit marker on retry")
            return self.worker_result(["marker"], self.git("rev-parse", "HEAD"))

        rc, result = self.start_worker(
            coder, [CHECK], "--spot-checks", "normal", "--max-retries", "1", expected_calls=2,
        )
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["retry_count"], 1)
        self.assertEqual(self.cloud.checks, [(C, CHECK)])

    def test_spot_gate_retry_requests_fresh_approval(self):
        self.check_spot_retry_requests_fresh_approval("GATING")

    def test_spot_preflight_retry_requests_fresh_approval(self):
        (self.repo / ".omb-runner.json").write_text(json.dumps({
            "verification_policy": {
                "version": 1, "merge_review_profile": "codex-sol",
                "stages": {"slice": {}, "pr": {}, "merge": {"test_commands": ["true"]}},
            },
        }))
        self.git("add", ".omb-runner.json")
        self.git("commit", "-qm", "Enable verification preflight")
        self.check_spot_retry_requests_fresh_approval("VERIFYING")

    def check_spot_retry_requests_fresh_approval(self, pending_step):
        self.budget(60)
        marker = self.repo / "marker"

        def coder(request, config):
            self.assertEqual(request.step_name, "exec")
            if marker.exists():
                self.assertIn("working_tree_dirty", request.prompt)
            else:
                marker.write_text("first candidate\n")
            self.git("add", marker.name)
            self.git("commit", "-qm", "Commit candidate")
            return self.worker_result([marker.name], self.git("rev-parse", "HEAD"))

        rc, paused = self.start_worker(coder, [CHECK], "--spot-checks", "normal", "--max-retries", "1")
        self.assertEqual(rc, 11, paused)
        cfg = RunnerConfig.from_env(state_dir=self.state)
        conn = self.enterContext(closing(store.connect(cfg.db_path)))
        run_id = paused["run_id"]
        original = store.load_run(conn, run_id)
        self.assertEqual(original["pause_reason"], "spot_budget_approval")
        self.assertEqual(original["context"]["pending_approval_step"], pending_step)
        marker.write_text("dirty when approved\n")

        with patch.object(state_machine, "run_cli", side_effect=coder) as retried:
            paused = state_machine.approve_run(conn, cfg, run_id, run_now=True, now_fn=lambda: 1001)
        self.assertEqual(retried.call_count, 1)
        self.assertEqual(paused["state"], "PAUSED_APPROVAL", paused)
        self.assertEqual(paused["pause_reason"], "spot_budget_approval")
        self.assertEqual(paused["retry_count"], 1)
        replacement = store.load_run(conn, run_id)
        self.assertNotEqual(original["current_sha"], replacement["current_sha"])
        self.assertNotEqual(original["context"]["pending_spot"]["batch"],
                            replacement["context"]["pending_spot"]["batch"])
        self.assertFalse(self.cloud.actions)
        self.assertIsNone(paused["spot_report"]["receipt"])

        done = state_machine.approve_run(conn, cfg, run_id, run_now=True, now_fn=lambda: 1002)
        self.assertEqual(done["state"], "DONE", done)
        self.assertEqual(done["spot_report"]["revision"], replacement["current_sha"])
        self.assertEqual(self.cloud.checks, [(C, CHECK)])
        with closing(policy.open_ledger(policy.Policy.read(str(self.repo)), readonly=True)) as ledger:
            self.assertEqual(ledger.execute("SELECT COUNT(*) FROM charges").fetchone()[0], 1)

    def test_non_spot_start_preserves_commitless_worker_default(self):
        rc, result, prompt = self.start_dirty_worker(["true"])
        self.assertNotIn("커밋 필수 규칙(require_clean_commit)", prompt)
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["state"], "DONE")

    def test_ssh_file_preflight_happens_before_reserving_money(self):
        (self.home / "id").chmod(0o644)
        with self.assertRaisesRegex(spot.Unavailable, "permissions"):
            self.batch(CHECK)
        self.assertFalse(self.cloud.actions)
        self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())

    def test_failure_before_vm_acquisition_settles_unused_reservation(self):
        self.settings.update(reuse=True, local_commands=["true"])
        self.write("spot.json", self.settings)
        spot.bind(self.ctx, str(self.repo), "normal", "pr")
        cfg = policy.Policy.read(str(self.repo))

        def lose_owner_after_reserving(_duration):
            return not cfg.ledger.exists()

        for commands, guard, error in (
            (["true", CHECK], None, "FileNotFoundError"),
            ([CHECK], lose_owner_after_reserving, "lost the run"),
        ):
            with self.subTest(error=error):
                if cfg.ledger.exists():
                    cfg.ledger.unlink()
                with self.assertRaisesRegex(spot.Unavailable, error):
                    spot.run_checks(self.run_info, self.ctx, commands, self.paths[:len(commands)], {}, 10,
                                    local=lambda _: (0, False), guard=guard)
                self.assertFalse(self.cloud.actions)
                with closing(sqlite3.connect(cfg.ledger)) as db:
                    self.assertEqual(db.execute("SELECT amount, settled FROM charges").fetchall(), [(0, 1)])

    def test_failed_idle_claim_settles_new_reservation_without_refunding_idle_worker(self):
        cfg = self.enable_reuse()
        self.batch(CHECK, timeout=3600)
        self.cloud.actions.clear()
        with closing(sqlite3.connect(cfg.ledger)) as db:
            before = db.execute("SELECT amount, settled FROM charges").fetchone()
            db.execute("""CREATE TRIGGER reject_idle_claim BEFORE DELETE ON idle
                       BEGIN SELECT RAISE(ABORT, 'idle claim failed'); END""")
            db.commit()
            with self.assertRaisesRegex(spot.Unavailable, "IntegrityError"):
                self.batch(OTHER)
            self.assertEqual(db.execute("SELECT amount, settled FROM charges ORDER BY rowid").fetchall(),
                             [before, (0, 1)])
            self.assertEqual(db.execute("SELECT receipt FROM idle").fetchall(), [(1,)])
        self.assertFalse(self.cloud.actions)

    def test_vm_setup_error_before_first_gce_call_settles_unused_reservation(self):
        self.settings["local_commands"] = ["true"]
        self.write("spot.json", self.settings)
        spot.bind(self.ctx, str(self.repo), "normal", "pr")

        def lose_key_after_initial_preflight(index):
            (self.home / "id.pub").unlink()
            self.paths[index].parent.mkdir()
            self.paths[index].write_text("local check passed\n")
            return 0, False

        with self.assertRaisesRegex(spot.Unavailable, "invalid SSH identity"):
            spot.run_checks(self.run_info, self.ctx, ["true", CHECK], self.paths[:2], {}, 10,
                            local=lose_key_after_initial_preflight)
        self.assertFalse(self.cloud.actions)
        cfg = policy.Policy.read(str(self.repo))
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT amount, settled FROM charges").fetchall(), [(0, 1)])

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

    def test_gcp_vm_type_and_short_zone_capacity_messages_fail_over(self):
        messages = [
            f"An e2-standard-8 VM instance is currently unavailable in the {C} zone.",
            f"A e2-standard-8 VM instance is currently\nunavailable in the 'projects/test-01/zones/{C}' zone.",
            f"A e2-standard-8 VM instance with 1 persistent disk is currently unavailable in the {C} zone.",
            f"A e2-standard-8 VM instance with 2 persistent disks and\n1 local SSD is currently\n"
            f"unavailable in the {C} zone.",
            f"An e2-standard-8 VM instance is currently unavailable in the {C} zone, because of high demand.",
            f"A e2-standard-8 VM instance with 1 persistent disk is currently unavailable in the {C} zone "
            f"because of insufficient capacity.",
            f"A e2-standard-8 VM instance is currently\nunavailable in the 'projects/test-01/zones/{C}' zone,\n"
            f"because of a temporary stockout.",
            f"The zone '{C}' does not have enough resources available to fulfill the request.",
        ]
        for msg in messages:
            with self.subTest(msg=msg):
                self.cloud.actions.clear()
                self.cloud.checks.clear()
                self.cloud.fail[C, "create"] = msg
                self.assertEqual(self.batch(CHECK)[0]["zone"], A)
                with closing(sqlite3.connect(policy.Policy.read(str(self.repo)).ledger)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM charges WHERE settled=0").fetchone()[0], 0)
        documented = messages[2]
        non_capacity = [
            documented.replace(C, A),
            documented.replace("e2-standard-8", "e2-standard-16"),
            messages[4].replace(C, A),
            messages[5].replace("e2-standard-8", "e2-standard-16"),
            f"Required 'compute.instances.create' permission in {C} for an e2-standard-8 VM instance.",
            f"An e2-standard-8 VM instance in the {C} zone failed to start for an unknown reason.",
        ]
        for msg in non_capacity:
            with self.subTest(msg=msg):
                self.cloud.actions.clear()
                self.cloud.checks.clear()
                self.cloud.fail[C, "create"] = msg
                with self.assertRaisesRegex(spot.Unavailable, "create"):
                    self.batch(CHECK)
                self.assertEqual(self.cloud.actions, [(C, "create")])

    def test_gcloud_yaml_capacity_codes_fail_over_and_settle_reservation(self):
        header = "ERROR: (gcloud.compute.instances.create) Some requests did not succeed:\n"
        for code in ("ZONE_RESOURCE_POOL_EXHAUSTED", "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",
                     "POOL_CAPACITY_INSUFFICIENT"):
            with self.subTest(code=code):
                self.cloud.actions.clear()
                self.cloud.fail[C, "create"] = (
                    f"{header}---\ncode: {code}\n"
                    "errorDetails:\n- errorInfo:\n    reason: POOL_CAPACITY_INSUFFICIENT\n"
                    "message: |\n  No suitable host.\n  Retry the request later.\n"
                )
                self.assertEqual(self.batch(CHECK)[0]["zone"], A)
                self.assertEqual([action for action in self.cloud.actions if action[1] == "create"],
                                 [(C, "create"), (A, "create")])
                with closing(sqlite3.connect(policy.Policy.read(str(self.repo)).ledger)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM charges WHERE settled=0").fetchone()[0], 0)

    def test_gcloud_yaml_ignores_nested_or_conflicting_capacity_codes(self):
        header = "ERROR: (gcloud.compute.instances.create) Some requests did not succeed:\n"
        for response in (
            "---\ncode: UNKNOWN\nmessage: |\n  code: ZONE_RESOURCE_POOL_EXHAUSTED\n",
            "---\ncode: ZONE_RESOURCE_POOL_EXHAUSTED\n---\ncode: QUOTA_EXCEEDED\n",
        ):
            with self.subTest(response=response):
                self.cloud.actions.clear()
                self.cloud.fail[C, "create"] = header + response
                with self.assertRaises(spot.Unavailable):
                    self.batch(CHECK)
                self.assertEqual(self.cloud.actions, [(C, "create")])

    def test_gcloud_plain_error_list_can_report_a_capacity_code(self):
        self.cloud.fail[C, "create"] = (
            "ERROR: (gcloud.compute.instances.create) Some requests did not succeed:\n"
            " - POOL_CAPACITY_INSUFFICIENT\n"
        )
        self.assertEqual(self.batch(CHECK)[0]["zone"], A)

    def test_warm_vm_from_previous_utc_month_does_not_shift_budget(self):
        cfg = self.enable_reuse()
        now = int(datetime.now(UTC).timestamp())
        prev_month = "2026-01"
        current_month = datetime.now(UTC).strftime("%Y-%m")
        self.assertNotEqual(prev_month, current_month)
        big_hold = 36 * policy.USD
        cfg.ledger.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(policy.open_ledger(cfg, create=True)) as db:
            policy.initialize_ledger(db)
            item = {
                "token": "a" * 32, "id": "101", "zone": C,
                "key": "ssh-ed25519 YWJj", "parked": now - 10,
                "deadline": now + 20 * 3600, "rate": cfg.spot_rate, "hold": big_hold,
            }
            rid = db.execute(
                "INSERT INTO charges(month,started,amount,settled) VALUES(?,?,?,1)",
                (prev_month, now - 60, big_hold),
            ).lastrowid
            db.execute(
                "INSERT INTO idle(receipt,policy,parked,deadline,data) VALUES(?,?,?,?,?)",
                (rid, cfg.fingerprint(), item["parked"], item["deadline"], json.dumps(item)),
            )
            db.commit()
        self.budget(59.22)
        results = self.batch(CHECK)
        self.assertEqual(results[0]["zone"], C)
        self.assertFalse(self.ctx["spot_report"]["attempts"][0]["reused"])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            prev_amt, = db.execute("SELECT amount FROM charges WHERE month=?", (prev_month,)).fetchone()
            cur_amt, = db.execute(
                "SELECT COALESCE(SUM(amount),0) FROM charges WHERE month=?", (current_month,)
            ).fetchone()
            idle_receipts = [r[0] for r in db.execute("SELECT receipt FROM idle").fetchall()]
        self.assertEqual(prev_amt, big_hold)
        self.assertLess(59.22 * policy.USD + cur_amt, 60 * policy.USD)
        self.assertIn(rid, idle_receipts)

    def test_concurrent_approve_run_issues_only_one_spot_token(self):
        self.budget(60)
        cfg = RunnerConfig(state_dir=self.state)
        conn1 = self.enterContext(closing(store.connect(self.state / "runs.sqlite3")))
        conn2 = self.enterContext(closing(store.connect(self.state / "runs.sqlite3")))
        self.seed_spot_gate(conn1, "r-race")
        paused = state_machine.drive(conn1, cfg, "r-race", now_fn=lambda: 102)
        self.assertEqual(paused["state"], "PAUSED_APPROVAL")

        real_load = store.load_run
        stale_snapshot = real_load(conn1, "r-race")
        fired = False

        def interleave_load(conn, run_id):
            nonlocal fired
            if conn is conn1 and not fired:
                fired = True
                # Second caller approves the same PAUSED_APPROVAL snapshot first.
                state_machine.approve_run(conn2, cfg, run_id, run_now=False, now_fn=lambda: 103)
                return stale_snapshot
            return real_load(conn, run_id)

        with patch.object(store, "load_run", side_effect=interleave_load):
            with self.assertRaisesRegex(state_machine.RunnerError, "run_not_paused_for_approval"):
                state_machine.approve_run(conn1, cfg, "r-race", run_now=False, now_fn=lambda: 104)

        events = [e for e in store.list_transition_events(conn1, "r-race") if e["reason"] == "operator_approved"]
        self.assertEqual(len(events), 1)
        final = store.load_run(conn1, "r-race")
        self.assertEqual(final["state"], "GATING")
        self.assertIn("token", final["context"]["spot_approval"])

    def test_stale_approve_cannot_authorize_a_replacement_budget_request(self):
        self.budget(50)
        self.cloud.fail[C, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.cloud.fail[A, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        cfg = RunnerConfig.from_env(state_dir=self.state)
        first = self.enterContext(closing(store.connect(cfg.db_path)))
        second = self.enterContext(closing(store.connect(cfg.db_path)))
        self.seed_spot_gate(first, "r1")
        self.assertEqual(state_machine.drive(first, cfg, "r1", now_fn=lambda: 102)["state"], "PAUSED_APPROVAL")
        real_load = store.load_run
        original = real_load(first, "r1")
        self.assertFalse(original["context"]["pending_spot"]["over_budget"])
        replacement = None

        def interleave_load(conn, run_id):
            nonlocal replacement
            if conn is first and replacement is None:
                self.budget(60)
                state_machine.approve_run(second, cfg, run_id, run_now=True, now_fn=lambda: 103)
                replacement = real_load(second, run_id)
                self.assertEqual(replacement["state"], "PAUSED_APPROVAL")
                self.assertTrue(replacement["context"]["pending_spot"]["over_budget"])
                return original
            return real_load(conn, run_id)

        with patch.object(store, "load_run", side_effect=interleave_load):
            with self.assertRaisesRegex(state_machine.RunnerError, "approval_request_changed"):
                state_machine.approve_run(first, cfg, "r1", now_fn=lambda: 104)
        self.assertEqual(real_load(first, "r1"), replacement)
        self.assertNotIn((B, "describe"), self.cloud.actions)

    def test_approval_transaction_detects_replacement_across_state_directories(self):
        self.budget(50)
        self.cloud.fail[C, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.cloud.fail[A, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        database = self.home / "shared.sqlite3"
        cfg = RunnerConfig.from_env(state_dir=self.state, db_path=database)
        other_cfg = RunnerConfig.from_env(state_dir=self.home / "other-state", db_path=database)
        first = self.enterContext(closing(store.connect(cfg.db_path)))
        second = self.enterContext(closing(store.connect(other_cfg.db_path)))
        self.seed_spot_gate(second, "r1")
        self.assertEqual(state_machine.drive(second, other_cfg, "r1", now_fn=lambda: 102)["state"], "PAUSED_APPROVAL")
        original = store.load_run(first, "r1")
        self.assertFalse(original["context"]["pending_spot"]["over_budget"])
        replacement = None

        def replace_after_approval_read():
            nonlocal replacement
            self.budget(60)
            state_machine.approve_run(second, other_cfg, "r1", run_now=True, now_fn=lambda: 103)
            replacement = store.load_run(second, "r1")
            self.assertEqual(replacement["state"], "PAUSED_APPROVAL")
            self.assertTrue(replacement["context"]["pending_spot"]["over_budget"])
            return 104

        with self.assertRaisesRegex(state_machine.RunnerError, "^approval_request_changed$"):
            state_machine.approve_run(first, cfg, "r1", now_fn=replace_after_approval_read)
        self.assertEqual(store.load_run(first, "r1"), replacement)
        self.assertNotIn((B, "describe"), self.cloud.actions)

    def test_spot_resume_uses_database_owner_across_state_directories(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("OMB_VM_CAPACITY", None)
        database = self.home / "shared.sqlite3"
        first = self.enterContext(closing(store.connect(database)))
        second = self.enterContext(closing(store.connect(database)))
        config = RunnerConfig(state_dir=self.state)
        other_config = RunnerConfig(state_dir=self.home / "other-state")
        keys = self.seed_spot_gate(first, "r1")
        resumed = []

        def overlapping_create(argv, **kwargs):
            if argv[:4] == ["gcloud", "compute", "instances", "create"] and not resumed:
                resumed.append(None)
                resumed[0] = state_machine.resume_run(second, other_config, "r1", now_fn=lambda: 103)["state"]
                self.assertEqual(resumed[0], "GATING")
                self.assertFalse(store.renew_run_leases(
                    second, "r1", keys, now=103, ttl_sec=1800, pid=os.getpid() + 1, state="GATING",
                ))
            return self.cloud(argv, **kwargs)

        with patch.object(gce, "_call", side_effect=overlapping_create):
            done = state_machine.resume_run(first, config, "r1", now_fn=lambda: 102)
        self.assertEqual(done["state"], "DONE", done)
        self.assertEqual(resumed, ["GATING"])
        self.assertEqual(self.cloud.actions.count((C, "create")), 1)
        self.assertIsNone(store.load_run(first, "r1")["owner_pid"])
        with closing(sqlite3.connect(policy.Policy.read(str(self.repo)).ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM charges").fetchone()[0], 1)

    def test_stale_spot_quota_resume_preserves_completed_run_and_released_leases(self):
        database = self.home / "shared.sqlite3"
        first = self.enterContext(closing(store.connect(database)))
        second = self.enterContext(closing(store.connect(database)))
        config = RunnerConfig(state_dir=self.state)
        other_config = RunnerConfig(state_dir=self.home / "other-state")
        run_id = "quota-race"
        task = {"write_paths": ["check"], "resources": ["compiler"], "verification": [CHECK]}
        ctx = {**self.ctx, "task_snapshot": task, "last_worker_result": {"commit_sha": self.sha},
               "paused_from_state": "VERIFYING"}
        store.create_run(first, run_id=run_id, plan_id="p", task_id="t", repo_root=str(self.repo),
                         base_sha=self.git("rev-parse", "HEAD^"), authorized=True, context=ctx,
                         max_retries=0, now=100)
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
            store.commit_step(first, run_id, next_state=state, reason="fixture",
                              context=ctx, current_sha=self.sha, now=101)
        store.commit_step(first, run_id, next_state="PAUSED_QUOTA", reason="quota_exhausted",
                          context=ctx, resume_after=102, now=101)
        real_load = store.load_run
        resumed = False

        def interleave_load(conn, key):
            nonlocal resumed
            snapshot = real_load(conn, key)
            if conn is first and not resumed:
                resumed = True
                done = state_machine.resume_run(second, other_config, key, now_fn=lambda: 102)
                self.assertEqual(done["state"], "DONE", done)
            return snapshot

        with patch.object(store, "load_run", side_effect=interleave_load):
            done = state_machine.resume_run(first, config, run_id, now_fn=lambda: 103)

        self.assertEqual(done["state"], "DONE", done)
        self.assertEqual(self.cloud.actions.count((C, "create")), 1)
        self.assertEqual(first.execute("SELECT COUNT(*) FROM resource_leases").fetchone()[0], 0)
        transitions = store.list_transition_events(first, run_id)
        self.assertEqual(sum(event["reason"] == "quota_cooldown_elapsed_resume" for event in transitions), 1)

    def test_spec_approval_reacquires_gating_leases_for_spot_renew(self):
        cfg = RunnerConfig(state_dir=self.state)
        conn = self.enterContext(closing(store.connect(self.state / "runs.sqlite3")))
        ctx = {
            **self.ctx,
            "task_snapshot": {"write_paths": ["check"], "resources": ["compiler"], "verification": [CHECK]},
            "pending_approval_step": "GATING",
            "pending_spec_approval": {"paths": ["spec.md"], "fingerprint": "fp", "sha": self.sha},
            "question": "Approve spec change?",
        }
        store.create_run(conn, run_id="r-spec", plan_id="p", task_id="t", repo_root=str(self.repo),
                         base_sha=self.sha, authorized=True, context=ctx, max_retries=0, now=100)
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
            store.commit_step(conn, "r-spec", next_state=state, reason="fixture", context=ctx, now=101)
        store.commit_step(conn, "r-spec", next_state="PAUSED_APPROVAL",
                          reason="spec_change_requires_approval",
                          pause_reason="spec_change_requires_approval", context=ctx, now=102)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM resource_leases WHERE run_id='r-spec'").fetchone()[0], 0)

        done = state_machine.approve_run(conn, cfg, "r-spec", run_now=False, now_fn=lambda: 103)
        self.assertEqual(done["state"], "GATING")
        keys = store.build_resource_keys(str(self.repo), ["check"], ["compiler"])
        rows = conn.execute(
            "SELECT resource_key, owner_step FROM resource_leases WHERE run_id='r-spec' ORDER BY resource_key"
        ).fetchall()
        self.assertEqual([(r["resource_key"], r["owner_step"]) for r in rows], [(k, "GATING") for k in keys])
        self.assertTrue(store.claim_waiting_run(conn, store.load_run(conn, "r-spec"), pid=os.getpid(), now=104))
        self.assertTrue(store.renew_run_leases(
            conn, "r-spec", keys, now=104, ttl_sec=1800, pid=os.getpid(), state="GATING",
        ))

    def approve_after_paid_gate(self, *, mutate_log=False, mutate_timeout=False):
        spec = self.repo / "spec.md"
        spec.write_text("Old contract\n")
        (self.repo / ".omb-runner.json").write_text(json.dumps({"protected_spec_paths": ["spec.md"]}))
        self.git("add", "spec.md", ".omb-runner.json")
        self.git("commit", "-qm", "Protect the existing spec")

        def coder(_request, _config):
            spec.write_text("Changed contract\n")
            self.git("commit", "-qam", "Change the protected spec")
            return self.worker_result(["spec.md"], self.git("rev-parse", "HEAD"))

        rc, paused = self.start_worker(coder, [CHECK], "--spot-checks", "normal", write_paths=["spec.md"])
        self.assertEqual(rc, 11, paused)
        self.assertEqual(paused["pause_reason"], "spec_change_requires_approval", paused)
        before, = paused["gate_summary"]["checks"]["verification"]
        if mutate_log:
            Path(before["log_path"]).write_text("replaced log\n")
        cfg = RunnerConfig.from_env(state_dir=self.state)
        if mutate_timeout:
            cfg = replace(cfg, default_gate_timeout_sec=cfg.default_gate_timeout_sec + 1)
        with closing(store.connect(cfg.db_path)) as conn:
            done = state_machine.approve_run(conn, cfg, paused["run_id"], run_now=True, now_fn=lambda: 1001)
            self.assertEqual(done["state"], "DONE", done)
            after, = done["gate_summary"]["checks"]["verification"]
        ledger = policy.Policy.read(str(self.repo)).ledger
        with closing(sqlite3.connect(ledger)) as db:
            receipts, = db.execute("SELECT COUNT(*) FROM charges").fetchone()
        return before, after, receipts

    def test_spec_approval_reuses_matching_paid_gate_evidence(self):
        before, after, receipts = self.approve_after_paid_gate()
        self.assertEqual(self.cloud.checks, [(C, CHECK)])
        self.assertEqual(receipts, 1)
        self.assertEqual(before, after)

    def test_spec_approval_reruns_paid_gate_if_log_changed(self):
        before, after, receipts = self.approve_after_paid_gate(mutate_log=True)
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, CHECK)])
        self.assertEqual(receipts, 2)
        self.assertNotEqual(before["log_path"], after["log_path"])

    def test_spec_approval_reruns_paid_gate_if_inputs_changed(self):
        before, after, receipts = self.approve_after_paid_gate(mutate_timeout=True)
        self.assertEqual(self.cloud.checks, [(C, CHECK), (C, CHECK)])
        self.assertEqual(receipts, 2)
        self.assertNotEqual(before["log_path"], after["log_path"])

    def test_invalid_public_key_content_fails_before_reserving_money(self):
        pub = self.home / "id.pub"
        for content in (b"ssh-rsa YWJj test\n", b"not-a-key\n", b"\xff\xfe", b"ssh-ed25519 YWJj\nssh-ed25519 YWJj\n"):
            with self.subTest(content=content):
                pub.write_bytes(content)
                pub.chmod(0o600)
                with self.assertRaisesRegex(spot.Unavailable, "ed25519"):
                    self.batch(CHECK)
                self.assertFalse(self.cloud.actions)
                self.assertFalse(policy.Policy.read(str(self.repo)).ledger.exists())

    def test_resume_due_on_isolated_non_spot_db_never_touches_host_spot(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK)
        iso_dir = self.home / "iso"
        iso_db = iso_dir / "runner.sqlite3"
        iso_dir.mkdir()
        with closing(store.connect(iso_db)) as conn:
            store.create_run(
                conn, run_id="plain", plan_id="p", task_id="t", repo_root=str(self.repo),
                base_sha=self.sha, authorized=True, context={"task_snapshot": {"verification": ["true"]}},
                max_retries=0, now=1000,
            )
            store.commit_step(conn, "plain", next_state="PAUSED_QUOTA", reason="quota",
                              pause_reason="quota_exhausted", resume_after=2000,
                              context={"task_snapshot": {"verification": ["true"]}}, now=1000)
        self.cloud.actions.clear()
        f = io.StringIO()
        with redirect_stdout(f):
            rc = cli.main(["--db", str(iso_db), "--state-dir", str(iso_dir), "resume", "--due"],
                          now_fn=lambda: 1500)
        out = json.loads(f.getvalue())
        self.assertEqual(rc, 0, out)
        self.assertNotIn("spot_cleanup", out)
        self.assertFalse(self.cloud.actions)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 1)

    def test_resume_due_honors_now_fn_for_spot_expiration(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            rc, done = self.review([CHECK], "--spot-checks", "normal")
        self.assertEqual(rc, 0, done)
        self.cloud.actions.clear()
        f = io.StringIO()
        with redirect_stdout(f):
            rc = cli.main(["--state-dir", str(self.state), "resume", "--due"], now_fn=lambda: 1599)
        out = json.loads(f.getvalue())
        self.assertEqual(rc, 0, out)
        self.assertNotIn("spot_cleanup", out)
        self.assertFalse(self.cloud.actions)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 1)

    def test_resume_due_accounts_for_time_spent_deleting_each_idle_worker(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            rc, done = self.review([CHECK], "--spot-checks", "normal")
            self.assertEqual(rc, 0, done)
            # A policy change prevents reusing the first VM but leaves it due for cleanup.
            self.write("spot.json", {**self.settings, "reuse": True, "local_commands": ["true"]})
            rc, done = self.review([CHECK], "--spot-checks", "normal")
            self.assertEqual(rc, 0, done)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            before = dict(db.execute("SELECT rowid, amount FROM charges"))
            parked = {receipt: json.loads(raw) for receipt, raw in db.execute("SELECT receipt, data FROM idle")}
        self.assertEqual(len(parked), 2)
        now = 1600

        def call(argv, **kwargs):
            nonlocal now
            result = self.cloud(argv, **kwargs)
            if argv[:4] == ["gcloud", "compute", "instances", "delete"]:
                now += 40
            return result

        f = io.StringIO()
        with redirect_stdout(f), patch.object(gce, "_call", side_effect=call):
            rc = cli.main(["--state-dir", str(self.state), "resume", "--due"], now_fn=lambda: now)
        out = json.loads(f.getvalue())
        self.assertEqual(rc, 0, out)
        receipts = out["spot_cleanup"]["released"]
        self.assertEqual(set(receipts), set(before))
        self.assertEqual(out["spot_cleanup"]["failed"], [])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            after = dict(db.execute("SELECT rowid, amount FROM charges"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)
        for index, receipt in enumerate(receipts, 1):
            item = parked[receipt]
            expected_idle = policy.charge(item["rate"], 600 + 40 * index)
            self.assertLess(expected_idle, item["hold"])
            self.assertEqual(after[receipt], before[receipt] - item["hold"] + expected_idle)

    def test_resume_due_releases_lock_and_resumes_quota_before_spot_cleanup(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            rc, done = self.review([CHECK], "--spot-checks", "normal")
        self.assertEqual(rc, 0, done)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            store.create_run(
                conn, run_id="q1", plan_id="p", task_id="t", repo_root=str(self.repo),
                base_sha=self.sha, authorized=True, context={"task_snapshot": {"verification": ["true"]}},
                max_retries=0, now=1000,
            )
            store.commit_step(conn, "q1", next_state="PAUSED_QUOTA", reason="quota",
                              pause_reason="quota_exhausted", resume_after=1200,
                              context={"task_snapshot": {"verification": ["true"]}}, now=1000)
        order = []
        import fcntl

        def fake_resume(conn, config, run_id, *, expected_run, now_fn=None):
            self.assertEqual(expected_run, store.load_run(conn, run_id))
            order.append(("resume", run_id))
            return {"run_id": run_id, "state": "DONE"}

        def fake_release_due(*, now_fn):
            lock_fd = os.open(self.state / "resume-due.lock", os.O_RDWR)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_free = True
            except BlockingIOError:
                lock_free = False
            finally:
                os.close(lock_fd)
            order.append(("cleanup", lock_free, now_fn()))
            return {"spot_cleanup": {"released": [1], "failed": []}}

        f = io.StringIO()
        with (
            redirect_stdout(f),
            patch.object(state_machine, "resume_run", side_effect=fake_resume),
            patch.object(spot.pool, "release_due", side_effect=fake_release_due),
        ):
            rc = cli.main(["--state-dir", str(self.state), "resume", "--due"], now_fn=lambda: 2000)
        out = json.loads(f.getvalue())
        self.assertEqual(rc, 0, out)
        self.assertEqual(order, [("resume", "q1"), ("cleanup", True, 2000)])
        self.assertEqual(out["resumed_count"], 1)
        self.assertEqual(out["spot_cleanup"]["released"], [1])

    def test_resume_due_error_still_deletes_idle_spot_after_unlocking(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            rc, done = self.review([CHECK], "--spot-checks", "normal")
        self.assertEqual(rc, 0, done)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            prior_charge, = db.execute("SELECT amount FROM charges").fetchone()
        ctx = {"task_snapshot": {"verification": ["true"]}}
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            store.create_run(
                conn, run_id="quota-error", plan_id="p", task_id="t", repo_root=str(self.repo),
                base_sha=self.sha, authorized=True, context=ctx, max_retries=0, now=1000,
            )
            store.commit_step(conn, "quota-error", next_state="PAUSED_QUOTA", reason="quota",
                              pause_reason="quota_exhausted", resume_after=1200, context=ctx, now=1000)
        order = []

        def fail_resume(conn, config, run_id, *, expected_run, now_fn=None):
            self.assertEqual(expected_run, store.load_run(conn, run_id))
            order.append(("resume", run_id))
            raise state_machine.RunnerError("unrelated quota resume error")

        def probe_delete(argv, **kwargs):
            if argv[:4] == ["gcloud", "compute", "instances", "delete"]:
                with (self.state / "resume-due.lock").open("rb") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    order.append(("delete", C))
            return self.cloud(argv, **kwargs)

        output = io.StringIO()
        with (redirect_stdout(output), patch.object(state_machine, "resume_run", side_effect=fail_resume),
              patch.object(gce, "_call", side_effect=probe_delete)):
            rc = cli.main(["--state-dir", str(self.state), "resume", "--due"], now_fn=lambda: 1601)

        self.assertEqual(rc, 2)
        result = json.loads(output.getvalue())
        self.assertEqual((result["status"], result["error"]), ("error", "unrelated quota resume error"))
        self.assertEqual(order, [("resume", "quota-error"), ("delete", C)])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)
            self.assertLess(db.execute("SELECT amount FROM charges").fetchone()[0], prior_charge)

    def test_ownership_loss_after_warm_claim_still_deletes_vm(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK)
        self.cloud.actions.clear()
        calls = 0

        def lose_after_claim(_duration):
            nonlocal calls
            calls += 1
            return calls <= 2  # passes pre-claim checks, fails before opening the warm VM

        with patch("time.time", return_value=1010):
            with self.assertRaisesRegex(spot.Unavailable, "lost the run"):
                spot.run_checks(self.run_info, self.ctx, [OTHER], self.paths[:1], {}, 10, guard=lose_after_claim)
        self.assertEqual(self.cloud.actions, [(C, "describe"), (C, "delete")])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT amount, settled FROM charges WHERE rowid=2").fetchone(),
                             (policy.charge(cfg.spot_rate, 60), 1))

    def test_ssh_keepalive_and_startup_probe_timeout_detects_preemption(self):
        seen_ssh = []
        base_call = self.cloud

        def call_with_probe_timeout(argv, *, timeout, data=b""):
            if argv[0] == "ssh" and argv[-1] == "true":
                seen_ssh.append(argv)
                if not self.cloud.lost:
                    self.cloud.lost.add(C)
                    raise subprocess.TimeoutExpired(argv, timeout)
            return base_call(argv, timeout=timeout, data=data)

        with patch.object(gce, "_call", side_effect=call_with_probe_timeout):
            results = self.batch(CHECK)
        self.assertEqual(results[0]["zone"], A)
        self.assertIn("ServerAliveInterval=15", seen_ssh[0])
        self.assertIn("ServerAliveCountMax=3", seen_ssh[0])

    def test_guest_enforces_log_bound_without_spooling_to_disk(self):
        noisy = "python3 -c 'import sys; sys.stdout.buffer.write(b\"x\" * (17 * 1024 * 1024))'"
        self.write("spot.json", {**self.settings, "commands": [noisy]})
        spot.bind(self.ctx, str(self.repo), "normal", "pr")
        # Call guest directly over pipe so we verify guest.py itself rejects >16 MiB
        # without using a temp log file on disk.
        payload = json.dumps({
            "id": "log-bound-1", "command": noisy, "timeout": 10, "env": {},
            "standard": False, "snapshot": __import__("hashlib").sha256(snapshot.package(str(self.repo), self.sha)).hexdigest(),
        }).encode() + b"\n" + snapshot.package(str(self.repo), self.sha)
        proc = subprocess.run(
            [sys.executable, "-I", "-c", gce._guest_program()],
            input=payload, capture_output=True, timeout=20,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"oversized check log", proc.stderr)
        self.assertNotIn("tempfile.TemporaryFile()", (Path(gce.__file__).parent / "guest.py").read_text())

    def test_ledger_open_rejects_symlinks_sidecars_and_world_readable_files(self):
        cfg = self.enable_reuse()
        outside = self.home / "outside.sqlite3"
        outside.write_bytes(b"")
        outside.chmod(0o600)
        cfg.ledger.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

        # 1. Symlinked ledger file
        cfg.ledger.symlink_to(outside)
        with self.assertRaisesRegex(spot.Unavailable, "symlink"):
            policy.preview_cost(cfg, 60, False)
        with self.assertRaisesRegex(spot.Unavailable, "symlink"):
            with policy.reserve(cfg, 60, urgent=False):
                pass
        with self.assertRaisesRegex(spot.Unavailable, "symlink"):
            spot.pool.claim(cfg, 60, policy.Reservation((C, A), 1, 0, False, month="2026-12"))
        self.assertEqual(spot.pool.release_due()["spot_cleanup"]["status"], "unavailable")
        cfg.ledger.unlink()

        # 2. Group/world-readable ledger file
        cfg.ledger.write_bytes(b"")
        cfg.ledger.chmod(0o644)
        with self.assertRaisesRegex(spot.Unavailable, "private regular file"):
            policy.open_ledger(cfg, readonly=True)
        cfg.ledger.chmod(0o600)

        # 3. Symlinked -wal sidecar
        wal = cfg.ledger.with_name(cfg.ledger.name + "-wal")
        wal.symlink_to(outside)
        with self.assertRaisesRegex(spot.Unavailable, "symlink"):
            policy.open_ledger(cfg, create=True)
        wal.unlink()

        # 4. Symlinked project ledger directory
        import shutil
        shutil.rmtree(cfg.ledger.parent)
        outside_dir = self.home / "outside-dir"
        outside_dir.mkdir(mode=0o700)
        cfg.ledger.parent.symlink_to(outside_dir)
        with self.assertRaisesRegex(spot.Unavailable, "symlink"):
            policy.open_ledger(cfg, create=True)

    def test_cleanup_refunds_only_after_delete_completes_or_instance_is_gone(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK)
        self.cloud.status[C] = "STOPPING"
        self.cloud.scheduling[C] = {
            "provisioningModel": "SPOT", "instanceTerminationAction": "DELETE",
        }
        self.cloud.fail[C, "delete"] = "manual stop still pending"
        with closing(sqlite3.connect(cfg.ledger)) as db:
            before, = db.execute("SELECT amount FROM charges WHERE rowid=1").fetchone()
        with patch("time.time", return_value=1601):
            result = spot.pool.release_due()
        self.assertEqual(result["spot_cleanup"]["failed"], [1])
        self.assertIn((C, "delete"), self.cloud.actions)
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 1)
            after, = db.execute("SELECT amount FROM charges WHERE rowid=1").fetchone()
        self.assertEqual(before, after)
        self.cloud.fail.clear()
        with patch("time.time", return_value=1602):
            result = spot.pool.release_due()
        self.assertEqual(result["spot_cleanup"]["released"], [1])
        with closing(sqlite3.connect(cfg.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)

    def test_numeric_delete_not_found_keeps_hold_until_named_instance_disappears(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK)
        self.cloud.fail[C, "delete"] = f"The resource 'projects/test-01/zones/{C}/instances/101' was not found"
        with closing(sqlite3.connect(cfg.ledger)) as db:
            before = db.execute("SELECT amount, settled FROM charges").fetchone()
            with patch("time.time", return_value=1601):
                result = spot.pool.release_due()
            self.assertEqual(result["spot_cleanup"], {"released": [], "failed": [1]})
            delete = self.cloud.actions.index((C, "delete"))
            self.assertIn((C, "describe"), self.cloud.actions[delete + 1:])
            self.assertEqual(db.execute("SELECT amount, settled FROM charges").fetchone(), before)
            self.assertEqual(db.execute("SELECT draining FROM idle").fetchall(), [(1,)])

            self.cloud.lost.add(C)
            with patch("time.time", return_value=1602):
                result = spot.pool.release_due()
            self.assertEqual(result["spot_cleanup"], {"released": [1], "failed": []})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM idle").fetchone()[0], 0)
            self.assertLess(db.execute("SELECT amount FROM charges").fetchone()[0], before[0])

    def test_stale_budget_approval_requires_a_fresh_decision(self):
        self.budget(50)
        self.cloud.fail[C, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.cloud.fail[A, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        with self.assertRaises(spot.ApprovalRequired):
            self.batch(CHECK)
        self.assertFalse(self.ctx["pending_spot"]["over_budget"])
        spot.approve(self.ctx)
        with closing(sqlite3.connect(policy.Policy.read(str(self.repo)).ledger)) as db:
            db.execute(
                "INSERT INTO charges(month,started,amount,settled) VALUES(?,?,?,1)",
                (datetime.now(UTC).strftime("%Y-%m"), 1000, 11 * policy.USD),
            )
            db.commit()
        with self.assertRaises(spot.ApprovalRequired):
            self.batch(CHECK)
        self.assertTrue(self.ctx["pending_spot"]["over_budget"])
        self.assertNotIn((B, "describe"), self.cloud.actions)
        spot.approve(self.ctx)
        result = self.batch(CHECK)
        self.assertEqual(result[0]["zone"], B)
        self.assertEqual(self.cloud.checks, [(B, CHECK)])

    def test_approval_month_mismatch_cannot_authorize_new_reservation(self):
        self.cloud.fail[C, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.cloud.fail[A, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        clock = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
        with patch.object(policy, "datetime") as policy_clock:
            policy_clock.now.side_effect = lambda tz: clock
            self.write("spot-budget.json", {
                "project": "test-01", "month": "2026-12", "other_micro_usd": 50 * policy.USD,
            })
            with self.assertRaises(spot.ApprovalRequired):
                self.batch(CHECK)
            spot.approve(self.ctx)

            def roll_month(statement):
                nonlocal clock
                if statement == "BEGIN IMMEDIATE":
                    clock = datetime(2027, 1, 1, tzinfo=UTC)
                    self.write("spot-budget.json", {
                        "project": "test-01", "month": "2027-01", "other_micro_usd": 50 * policy.USD,
                    })

            open_ledger = policy.open_ledger

            def trace_reservation(*args, **kwargs):
                db = open_ledger(*args, **kwargs)
                db.set_trace_callback(roll_month)
                return db

            with patch.object(policy, "open_ledger", side_effect=trace_reservation):
                with self.assertRaises(spot.ApprovalRequired):
                    self.batch(CHECK)
            self.assertEqual(self.ctx["pending_spot"]["month"], "2027-01")
            self.assertNotIn((B, "describe"), self.cloud.actions)
            spot.approve(self.ctx)
            self.assertEqual(self.batch(CHECK)[0]["zone"], B)

    def test_standard_fallback_accepts_omitted_provisioning_model_and_rejects_preemptible(self):
        self.cloud.fail[C, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.cloud.fail[A, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.cloud.stopped = False
        self.cloud.scheduling[B] = {}
        self.assertEqual(self.batch(CHECK)[0]["zone"], B)
        for scheduling in (
            {"provisioningModel": "STANDARD", "preemptible": True},
            {"preemptible": True},
            {"provisioningModel": "SPOT"},
        ):
            with self.subTest(scheduling=scheduling):
                self.cloud.actions.clear()
                self.cloud.checks.clear()
                self.cloud.scheduling[B] = scheduling
                with self.assertRaisesRegex(spot.Unavailable, "identity"):
                    self.batch(CHECK)
                self.assertEqual(self.cloud.actions, [(C, "create"), (A, "create"), (B, "describe")])

    def test_already_running_standard_worker_settles_extended_idle_time(self):
        self.budget(15)
        self.cloud.fail[C, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.cloud.fail[A, "create"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.cloud.stopped = False
        result = self.batch(CHECK)
        self.assertEqual(result[0]["zone"], B)
        self.assertNotIn((B, "start"), self.cloud.actions)
        with closing(sqlite3.connect(policy.Policy.read(str(self.repo)).ledger)) as db:
            amount, = db.execute("SELECT amount FROM charges").fetchone()
        self.assertGreaterEqual(
            amount, policy.charge(self.settings["standard_rate"], policy.IDLE_SECONDS)
        )

    def test_host_bounds_both_ssh_output_streams_while_streaming(self):
        script = (
            "import os\n"
            "chunk = b'x' * 65536\n"
            "for _ in range(200):\n"
            "    os.write(1, chunk)\n"
            "    os.write(2, chunk)\n"
        )
        with patch.object(gce, "_call", self.real_call):
            with self.assertRaisesRegex(spot.Unavailable, "oversized"):
                gce._call([sys.executable, "-c", script], timeout=10)
            proc = self.real_call(
                [sys.executable, "-c", "import sys; d=sys.stdin.buffer.read(); print(len(d)); sys.stderr.write('e')"],
                timeout=5, data=b"abc",
            )
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"3\n", b"e"))

    def test_host_accepts_eof_at_transport_limit(self):
        script = "import sys; sys.stdout.write('x' * 128); sys.stderr.write('y' * 128)"
        with patch.object(gce, "MAX_TRANSPORT_BYTES", 256):
            proc = self.real_call([sys.executable, "-c", script], timeout=5)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"x" * 128, b"y" * 128))

    def test_host_does_not_spawn_when_selector_setup_fails(self):
        with patch.object(gce.selectors, "DefaultSelector", side_effect=OSError("selector failed")), \
                patch.object(gce.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(OSError, "selector failed"):
                self.real_call([sys.executable], timeout=5)
        spawn.assert_not_called()

    def test_guest_does_not_spawn_when_selector_setup_fails(self):
        data = snapshot.package(str(self.repo), self.sha)
        header = {"snapshot": hashlib.sha256(data).hexdigest(), "command": CHECK, "env": {}, "timeout": 10}
        with io.TextIOWrapper(io.BytesIO(data)) as stdin, patch.object(guest.sys, "stdin", stdin), \
                patch.object(guest.selectors, "DefaultSelector", side_effect=OSError("selector failed")), \
                patch.object(guest.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(OSError, "selector failed"):
                guest._check(header, gce.wait_group, gce.terminate_process_group)
        spawn.assert_not_called()

    def test_empty_ledger_is_zero_cost_for_preview_and_claim(self):
        cfg = self.enable_reuse()
        cfg.ledger.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        cfg.ledger.write_bytes(b"")
        cfg.ledger.chmod(0o600)
        preview = policy.preview_cost(cfg, 60, False)
        self.assertEqual(preview.estimate, 15 * policy.USD)
        self.assertEqual(cfg.ledger.stat().st_size, 0)
        self.assertEqual(spot.pool.release_due(), {})
        ticket = policy.Reservation((C, A), 1, 0, False, month=datetime.now(UTC).strftime("%Y-%m"))
        self.assertIsNone(spot.pool.claim(cfg, 60, ticket))
        with policy.reserve(cfg, 60, urgent=False) as reserved:
            self.assertGreater(reserved.hold, 0)

    def test_controller_cleanup_and_resume_locks_reject_unsafe_files(self):
        decoy = self.home / "decoy"
        decoy.write_text("untouched")
        decoy.chmod(0o600)
        run_dir = self.home / "run-dir"
        run_dir.mkdir(mode=0o700)
        (run_dir / "spot.lock").symlink_to(decoy)
        with self.assertRaises(OSError):
            with spot.controller(run_dir):
                self.fail("acquired symlink controller lock")
        self.assertEqual(decoy.read_text(), "untouched")
        (run_dir / "spot.lock").unlink()
        (run_dir / "spot.lock").write_text("")
        (run_dir / "spot.lock").chmod(0o644)
        with self.assertRaises(OSError):
            with spot.controller(run_dir):
                self.fail("acquired readable controller lock")
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK)
        cleanup = cfg.ledger.parent / "spot-cleanup.lock"
        cleanup.write_text("")
        cleanup.chmod(0o600)
        with patch("time.time", return_value=1601):
            self.assertEqual(spot.pool.release_due()["spot_cleanup"]["released"], [1])
        cleanup.chmod(0o644)
        with patch("time.time", return_value=1602):
            self.assertEqual(spot.pool.release_due()["spot_cleanup"]["status"], "unavailable")
        cleanup.unlink()
        cleanup.symlink_to(decoy)
        self.assertEqual(spot.pool.release_due()["spot_cleanup"]["status"], "unavailable")
        self.assertEqual(decoy.read_text(), "untouched")
        state_dir = self.state / "resume-due-check"
        state_dir.mkdir(parents=True, mode=0o700)
        with closing(store.connect(state_dir / "runner.sqlite3")):
            pass
        resume_lock = state_dir / "resume-due.lock"
        resume_lock.write_text("")
        resume_lock.chmod(0o644)
        rc, error = self.command("--state-dir", str(state_dir), "resume", "--due")
        self.assertEqual(rc, 2)
        self.assertEqual(error["status"], "error")

    def test_instance_id_and_host_key_validation_are_shared(self):
        self.cloud.ids[C] = "1" * 21
        with self.assertRaisesRegex(spot.Unavailable, "identity"):
            self.batch(CHECK)
        self.assertFalse(self.cloud.checks)
        cfg = self.enable_reuse()
        with self.assertRaisesRegex(spot.Unavailable, "invalid idle"):
            gce.Worker.restore(cfg, {
                "zone": C, "token": "a" * 32, "id": "101",
                "key": "ssh-ed25519 YWJj\n", "deadline": 1,
            })
        self.assertEqual(gce.Worker.restore(cfg, {
            "zone": C, "token": "a" * 32, "id": "101",
            "key": "ssh-ed25519 YWJj", "deadline": 1,
        }).instance_id, "101")

    def test_vm_lifetime_is_shared_by_budget_quote_and_creation(self):
        cfg = self.enable_reuse()
        with patch("time.time", return_value=1000):
            self.batch(CHECK, timeout=10)
        create = next(
            r for r in self.cloud.requests if r[0] == "gcloud" and r[3] == "create"
        )
        duration = spot._duration(1, 10)
        lifetime = policy.worker_lifetime(cfg, duration)
        self.assertIn(f"--max-run-duration={lifetime}s", create)
        quote = policy.quote(cfg, duration, urgent=False, estimate=0)
        expected = (
            2 * policy.charge(cfg.spot_rate, lifetime)
            + policy.charge(cfg.standard_rate, duration + policy.IDLE_SECONDS)
        )
        self.assertEqual(quote.hold, expected)

    def test_guest_rejects_unsafe_standard_runner_lock(self):
        locks = self.home / "Developer/agent_machinery/runner/state/locks"
        locks.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = locks / "run-slot-0.lock"
        lock.write_text("")
        lock.chmod(0o644)
        data = snapshot.package(str(self.repo), self.sha)
        payload = json.dumps({
            "id": "lock-check", "command": "true", "timeout": 10, "env": {},
            "standard": True,
            "snapshot": __import__("hashlib").sha256(data).hexdigest(),
        }).encode() + b"\n" + data
        proc = subprocess.run(
            [sys.executable, "-I", "-c", gce._guest_program()],
            input=payload, capture_output=True, timeout=20,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"unsafe standard Runner lock", proc.stderr)

    def test_run_slot_lock_rejects_group_readable_existing_file(self):
        cfg = RunnerConfig(state_dir=self.state)
        locks = self.state / "locks"
        locks.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = locks / "run-slot-0.lock"
        lock.write_text("")
        lock.chmod(0o644)
        with self.assertRaises(OSError):
            with state_machine._acquire_run_slot_lock(cfg):
                self.fail("acquired shared run-slot lock")


class SpotDispatchTests(IsolatedRunnerTestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(temp).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.spot_cli = self.home / "mac spot cli"
        self.legacy_cli = self.home / "legacy cli"
        self.db = self.home / "spot runs #1.sqlite3"
        for path, name, code in ((self.spot_cli, "spot", 19), (self.legacy_cli, "legacy", 17)):
            path.write_text(f"#!/bin/sh\nprintf '%s\\n' {name} \"$@\"\nexit {code}\n")
            path.chmod(0o700)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, context_json TEXT NOT NULL)")
            db.execute(
                "INSERT INTO runs VALUES (?, ?)",
                ("known-spot", json.dumps({"spot_checks": {"mode": "normal", "policy": "p"}})),
            )
            db.execute("INSERT INTO runs VALUES (?, ?)", ("ordinary-run", json.dumps({})))
            db.execute("INSERT INTO runs VALUES (?, ?)", ("null-spot-run", json.dumps({"spot_checks": None})))
            db.commit()
        self.db.chmod(0o400)

    def dispatch(self, *args, db=None, env=None):
        entry = Path(__file__).resolve().parents[1] / "bin/omb-spot-dispatch"
        run_env = None if env is None else {**os.environ, **env}
        return subprocess.run([str(entry), "--spot-cli", str(self.spot_cli), "--legacy-cli", str(self.legacy_cli),
                               "--spot-db", str(db or self.db), "--", *args],
                              cwd=self.home, env=run_env, capture_output=True, text=True, timeout=10)

    def assert_delegated(self, result, backend, argv):
        self.assertEqual(result.returncode, {"spot": 19, "legacy": 17}[backend], result.stderr)
        self.assertEqual(result.stdout.splitlines(), [backend, *argv])

    def test_dispatch_explicit_spot_modes_and_preview_without_legacy(self):
        absent_db = self.home / "absent.sqlite3"
        for mode in ("normal", "urgent"):
            for flag in (["--spot-checks", mode], [f"--spot-checks={mode}"]):
                with self.subTest(flag=flag):
                    argv = ["review", "--repo", "/repo with spaces", "--preview-policy", *flag]
                    self.assert_delegated(self.dispatch("--local", *argv, db=absent_db), "spot", argv)
        self.assertFalse(absent_db.exists())

    def test_dispatch_spot_commands_reject_overrides_that_would_break_followups(self):
        other_db = self.home / "other.sqlite3"
        choices = (
            (["--db", str(other_db)], {"OMB_RUNNER_DB": str(self.db)}),
            ([f"--d={other_db}"], {}),
            (["--state-dir", str(other_db.parent)], {}),
            ([], {"OMB_RUNNER_DB": str(other_db)}),
            ([], {"OMB_RUNNER_STATE_DIR": str(other_db.parent)}),
        )
        for prefix, env in choices:
            with self.subTest(prefix=prefix, env=env):
                result = self.dispatch(*prefix, "start", "--spot-checks=normal", env=env)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("Spot commands require the database configured by --spot-db", result.stderr)
                self.assertEqual(result.stdout, "")
        for argv in (["start", "--spot-checks=normal"],
                     ["approve", "--run-id", "known-spot"],
                     ["resume", "--run-id", "known-spot"]):
            with self.subTest(argv=argv):
                args = ["--db", str(self.db), *argv]
                self.assert_delegated(self.dispatch(*args, env={"OMB_RUNNER_DB": str(other_db)}), "spot", args)
        self.assertFalse(other_db.exists())

    def test_dispatch_defaults_to_configured_database_for_start_and_followups(self):
        self.spot_cli.write_text('#!/bin/sh\nprintf "%s\\n" "$OMB_RUNNER_DB"\n')
        for argv in (["start", "--spot-checks=normal"], ["resume", "--run-id", "known-spot"]):
            result = self.dispatch(*argv, env={"OMB_RUNNER_DB": "", "OMB_RUNNER_STATE_DIR": ""})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.rstrip(), str(self.db))

    def test_dispatch_rejects_a_symlinked_configured_db_before_spot_start(self):
        linked_db = self.home / "linked.sqlite3"
        linked_db.symlink_to(self.db)
        for argv in (["start", "--spot-checks=normal"], ["resume", "--run-id", "known-spot"]):
            result = self.dispatch(*argv, db=linked_db)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("refusing symlink database", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_followup_run_id_abbreviations_match_cli(self):
        for args in (["status", "--run-i", "known-spot"],
                     ["resume", "--r=known-spot"],
                     ["approve", "--run-i=known-spot", "--run-now"],
                     ["cancel", "--ru", "known-spot", "--reason", "operator request"],
                     ["revoke-spec-successors", "--ru=known-spot", "--reason", "operator request"],
                     ["watch", "--run-id", "ordinary-run", "--r=known-spot", "--once"],
                     ["recover", "--run-", "known-spot", "--dry-run"]):
            with self.subTest(args=args):
                self.assert_delegated(self.dispatch(*args), "spot", args)
        for args in (["approve", "--run", "known-spot"], ["cancel", "--r", "known-spot"],
                     ["status", "--run-i=known-spot", "--run-id", "ordinary-run"]):
            with self.subTest(args=args):
                self.assert_delegated(self.dispatch(*args), "legacy", args)

    def test_dispatch_known_run_followups_read_existing_db_without_writing(self):
        before = self.db.read_bytes()
        for args in (["resume", "--run-id", "known-spot"],
                     ["status", "--run-id=known-spot", "--history"],
                     ["approve", "--run-id", "known-spot", "--run-now"],
                     ["cancel", "--run-id", "known-spot", "--reason", "operator request"],
                     ["recover", "--run-id=known-spot", "--dry-run"],
                     ["revoke-spec-successors", "--run-id", "known-spot", "--reason", "operator request"],
                     ["watch", "--run-id", "known-spot", "--once"]):
            with self.subTest(args=args):
                self.assert_delegated(self.dispatch("--local", *args), "spot", args)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(set(self.home.iterdir()), {self.spot_cli, self.legacy_cli, self.db})

    def test_dispatch_reads_live_and_checkpointed_wal_without_creating_sidecars(self):
        sidecars = [Path(str(self.db) + suffix) for suffix in ("-wal", "-shm")]
        self.db.chmod(0o600)
        argv = ["status", "--run-id", "only-in-wal"]
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            db.execute("PRAGMA wal_autocheckpoint=0")
            checkpointed = self.db.read_bytes()
            db.execute(
                "INSERT INTO runs VALUES (?, ?)",
                ("only-in-wal", json.dumps({"spot_checks": {"mode": "normal", "policy": "p"}})),
            )
            db.commit()
            self.assertEqual(self.db.read_bytes(), checkpointed)
            self.assertTrue(all(path.is_file() for path in sidecars))
            self.assert_delegated(self.dispatch(*argv), "spot", argv)
        self.assertFalse(any(path.exists() for path in sidecars))
        self.db.chmod(0o400)
        self.assert_delegated(self.dispatch(*argv), "spot", argv)
        self.assertFalse(any(path.exists() for path in sidecars))

    def test_dispatch_reads_wal_only_after_crash_and_rejects_symlinks(self):
        wal = Path(str(self.db) + "-wal")
        shm = Path(str(self.db) + "-shm")
        journal = Path(str(self.db) + "-journal")
        self.db.chmod(0o600)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute(
                "INSERT INTO runs VALUES (?, ?)",
                ("wal-only-spot", json.dumps({"spot_checks": {"mode": "normal", "policy": "p"}})),
            )
            db.commit()
            wal_bytes = wal.read_bytes()
        wal.write_bytes(wal_bytes)
        if shm.exists():
            shm.unlink()
        self.assertTrue(wal.is_file())
        self.assertFalse(shm.exists())
        argv = ["status", "--run-id", "wal-only-spot"]
        self.assert_delegated(self.dispatch(*argv), "spot", argv)

        # Clean up sidecars and verify symlink DB and sidecars (including dangling) are rejected.
        for sidecar in (wal, shm, journal):
            if sidecar.exists() or sidecar.is_symlink():
                sidecar.unlink()
        link_db = self.home / "link.sqlite3"
        link_db.symlink_to(self.db)
        res = self.dispatch("status", "--run-id", "known-spot", db=link_db)
        self.assertEqual(res.returncode, 2)
        self.assertIn("symlink", res.stderr)
        for sidecar in (wal, shm, journal):
            sidecar.symlink_to(self.home / "nonexistent")
            res = self.dispatch("status", "--run-id", "known-spot")
            self.assertEqual(res.returncode, 2, f"{sidecar.name}: {res.stderr}")
            self.assertIn("symlink", res.stderr)
            sidecar.unlink()

    def test_dispatch_validates_every_sidecar_and_reads_from_a_private_snapshot(self):
        from omb_runner.spot import dispatch

        mutable = self.home / "mutable.sqlite3"
        with closing(sqlite3.connect(mutable)) as db:
            db.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, context_json TEXT NOT NULL)")
            db.execute("INSERT INTO runs VALUES (?, ?)", ("mutable-spot", '{"spot_checks": {"mode": "normal"}}'))
            db.commit()
        mutable.chmod(0o600)
        wal = Path(str(mutable) + "-wal")
        wal.write_bytes(b"")
        wal.chmod(0o600)
        for suffix in ("-shm", "-journal"):
            sidecar = Path(str(mutable) + suffix)
            sidecar.symlink_to(self.home / "missing-sidecar")
            with self.subTest(suffix=suffix):
                with self.assertRaisesRegex(OSError, "symlink"):
                    dispatch._open_readonly_db(mutable)
            sidecar.unlink()
        wal.unlink()

        conn = dispatch._open_readonly_db(mutable)
        try:
            snapshot_path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
            self.assertNotEqual(snapshot_path.resolve(), mutable.resolve())
            self.assertTrue(snapshot_path.is_file())
            self.assertEqual(
                conn.execute("SELECT run_id FROM runs WHERE run_id='mutable-spot'").fetchone()[0],
                "mutable-spot",
            )
            self.assertFalse(any(Path(str(mutable) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")))
        finally:
            conn.close()
        self.assertFalse(snapshot_path.exists())

    def test_dispatch_bounds_retries_when_journal_appears_during_every_copy(self):
        from omb_runner.spot import dispatch

        journal = Path(str(self.db) + "-journal")
        real_sidecars = dispatch._sidecars
        for command in ("status", "approve", "resume"):
            with self.subTest(command=command):
                appearances = iter([False, True] * 8 + [False, False])

                def oscillating_sidecars(db):
                    if next(appearances, False):
                        journal.touch()
                    else:
                        journal.unlink(missing_ok=True)
                    return real_sidecars(db)

                err = io.StringIO()
                with (patch.object(dispatch, "_sidecars", side_effect=oscillating_sidecars) as sidecars,
                      patch.object(dispatch.os, "execv", side_effect=OSError("unexpected delegation")) as delegate,
                      patch.object(sys, "stderr", err)):
                    code = dispatch.main([
                        "--spot-cli", str(self.spot_cli), "--legacy-cli", str(self.legacy_cli),
                        "--spot-db", str(self.db), "--", command, "--run-id", "known-spot",
                    ])
                self.assertEqual(code, 2)
                self.assertIn("database changed during snapshot", err.getvalue())
                self.assertEqual(sidecars.call_count, 6)
                delegate.assert_not_called()

    def test_dispatch_handles_vm_flag_env_db_precedence_and_shared_db(self):
        # Explicit --vm (before or after subcommand, = or space) always routes to legacy.
        for args in (
            ["status", "--run-id", "known-spot", "--vm=legacy"],
            ["status", "--run-id", "known-spot", "--vm", "legacy"],
            ["--vm=legacy", "status", "--run-id", "known-spot"],
            ["--vm", "legacy", "status", "--run-id", "known-spot"],
        ):
            with self.subTest(vm_args=args):
                self.assert_delegated(self.dispatch(*args), "legacy", args)

        # Ordinary runs in the same shared DB route to legacy.
        for run_id in ("ordinary-run", "null-spot-run"):
            args = ["status", "--run-id", run_id]
            self.assert_delegated(self.dispatch(*args), "legacy", args)

        # Match RunnerConfig.from_env precedence:
        # --db > OMB_RUNNER_DB > --state-dir/runner.sqlite3 > OMB_RUNNER_STATE_DIR/runner.sqlite3 > default.
        other_db = self.home / "other.sqlite3"
        other_state = self.home / "other_state"
        argv = ["status", "--run-id", "known-spot"]
        self.assert_delegated(self.dispatch(*argv, env={"OMB_RUNNER_DB": str(other_db)}), "legacy", argv)
        self.assert_delegated(self.dispatch(*argv, env={"OMB_RUNNER_STATE_DIR": str(other_state)}), "legacy", argv)
        self.assert_delegated(
            self.dispatch("--state-dir", str(other_state), *argv, env={"OMB_RUNNER_DB": str(self.db)}),
            "spot", ["--state-dir", str(other_state), *argv],
        )
        self.assert_delegated(
            self.dispatch("--db", str(other_db), *argv, env={"OMB_RUNNER_DB": str(self.db)}),
            "legacy", ["--db", str(other_db), *argv],
        )
        named_state = self.home / "spot_state"
        named_state.mkdir()
        named_db = named_state / "runner.sqlite3"
        named_db.write_bytes(self.db.read_bytes())
        self.assert_delegated(
            self.dispatch("--state-dir", str(named_state), *argv,
                          db=named_db, env={"OMB_RUNNER_STATE_DIR": str(other_state)}),
            "spot", ["--state-dir", str(named_state), *argv],
        )

    def test_dispatch_ordinary_runs_and_unknown_ids_to_legacy_unchanged(self):
        for args in (["--local", "--db", "/custom db", "start", "--run-id", "known-spot"],
                     ["--state-dir=/custom state", "review", "--repo", "/repo", "--vm=custom"],
                     ["--db=/custom.sqlite3", "--state-dir", "/custom state", "resume", "--due"],
                     ["--db=/custom.sqlite3", "status", "--run-id", "known-spot"],
                     ["--local", "status", "--run-id=unknown"],
                     ["status", "--run-id", "' OR 1=1 --"],
                     ["check", "fixture", "--", "--spot-checks=normal", "--local"]):
            with self.subTest(args=args):
                self.assert_delegated(self.dispatch(*args), "legacy", args)
        missing = self.home / "missing" / "runner.sqlite3"
        args = ["status", "--run-id", "known-spot"]
        self.assert_delegated(self.dispatch(*args, db=missing), "legacy", args)
        self.assertFalse(missing.parent.exists())

    def test_dispatch_rejects_explicit_spot_and_vm_before_running_either_cli(self):
        for vm in (["--vm", "legacy"], ["--vm=legacy"]):
            with self.subTest(vm=vm):
                result = self.dispatch(*vm, "review", "--spot-checks=normal", "--preview-policy")
                self.assertNotIn(result.returncode, (0, 17, 19))
                self.assertIn("--vm", result.stderr)
                self.assertIn("--spot-checks", result.stderr)
