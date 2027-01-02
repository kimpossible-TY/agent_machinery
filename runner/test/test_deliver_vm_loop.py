"""End-to-end offline tests for unified `omb-runner deliver` VM compute loop."""
from __future__ import annotations

import base64
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from omb_runner import (
    deliver,
    delivery_prepush,
    merge_contract,
    merge_tests,
    pr_ownership as own,
    remote_vm,
    state_machine,
    store,
    trusted_review,
    vm_delivery,
)
from omb_runner.config import RunnerConfig
import test_deliver_loop as fixtures


def _make_remote_env(vm_root: Path, home_dir: Path, reviewer_dir: Path) -> dict[str, str]:
    """Environment for the disposable local subprocess standing in for the Linux VM."""
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home_dir),
        "OMB_ALLOW_NON_LINUX_SUPERVISOR_TEST": "1",
        "OMB_VM_DELIVERY_TEST_ROOT": str(vm_root),
        # Prove caller tokens never survive into the remote worker.
        "GH_TOKEN": "ghp_should_be_stripped_by_worker",
        "GITHUB_TOKEN": "ghp_should_be_stripped_by_worker",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }


class DeliverVmLoopUnitTests(unittest.TestCase):
    def test_omb_vm_dispatch_preserves_deliver_target_flags(self):
        cfg = remote_vm.RemoteVmConfig(enabled=True, project="proj", zone="z", instance="vm")
        for flag, expected_target in (("--vm", "vm"), ("--local", "local")):
            target, cleaned = remote_vm.decide_dispatch(
                [flag, "deliver", "--pr", "12"], remote_cfg=cfg, env={}
            )
            self.assertEqual(target, "local")
            self.assertEqual(cleaned, ["deliver", "--pr", "12", "--exec-target", expected_target])
        # Does not duplicate if --exec-target was already supplied.
        target, cleaned = remote_vm.decide_dispatch(
            ["--vm", "deliver", "--pr", "12", "--exec-target", "local"], remote_cfg=cfg, env={}
        )
        self.assertEqual(target, "local")
        self.assertEqual(cleaned, ["deliver", "--pr", "12", "--exec-target", "local"])

    def test_target_selection_auto_fallback_and_explicit_vm_rejection(self):
        disabled = remote_vm.RemoteVmConfig(enabled=False, project="proj", zone="z", instance="vm")
        enabled = remote_vm.RemoteVmConfig(enabled=True, project="proj", zone="z", instance="vm")
        gui_plan = {"verification_specs": [{"role": "gui-background", "strategy": "gui-background"}]}
        code_plan = {"verification_specs": [{"role": "code-reviewer", "strategy": "code-review-deep"}],
                     "test_commands": ["pytest -q"]}
        gh_origin = "https://github.com/kimpossible-TY/demo.git"

        # auto + disabled -> local fallback
        backend, info = vm_delivery.select_execution_backend(
            {"deliver_exec_target": "auto", "deliver_origin_url": gh_origin},
            verification_plan=code_plan, remote_cfg=disabled,
        )
        self.assertEqual(backend, "local")
        self.assertEqual(info["fallback_reason"], "remote_vm_disabled")

        # auto + enabled + code -> vm
        backend, endpoint = vm_delivery.select_execution_backend(
            {"deliver_exec_target": "auto", "deliver_origin_url": gh_origin},
            verification_plan=code_plan, remote_cfg=enabled,
        )
        self.assertEqual(backend, "vm")
        self.assertEqual(endpoint["host"], "vm.z.proj")

        # auto + gui-* -> local fallback
        backend, info = vm_delivery.select_execution_backend(
            {"deliver_exec_target": "auto", "deliver_origin_url": gh_origin},
            verification_plan=gui_plan, remote_cfg=enabled,
        )
        self.assertEqual(backend, "local")
        self.assertEqual(info["fallback_reason"], "gui_verification_requires_local_host")

        # auto + macOS command -> local fallback
        backend, info = vm_delivery.select_execution_backend(
            {"deliver_exec_target": "auto", "deliver_origin_url": gh_origin},
            commands=["swiftc main.swift"], remote_cfg=enabled,
        )
        self.assertEqual(backend, "local")
        self.assertEqual(info["fallback_reason"], "macos_command_requires_local_host")

        # auto + local origin -> local fallback
        backend, info = vm_delivery.select_execution_backend(
            {"deliver_exec_target": "auto", "deliver_origin_url": "/tmp/bare.git"},
            verification_plan=code_plan, remote_cfg=enabled,
        )
        self.assertEqual(backend, "local")
        self.assertEqual(info["fallback_reason"], "local_origin_url")

        # explicit --vm rejects disabled VM, gui-*, macOS commands, and local origin
        with self.assertRaisesRegex(ValueError, "VM disabled"):
            vm_delivery.select_execution_backend(
                {"deliver_exec_target": "vm", "deliver_origin_url": gh_origin},
                verification_plan=code_plan, remote_cfg=disabled,
            )
        with self.assertRaisesRegex(deliver.DeliverError, "gui_verification_requires_local_host"):
            vm_delivery.select_execution_backend(
                {"deliver_exec_target": "vm", "deliver_origin_url": gh_origin},
                verification_plan=gui_plan, remote_cfg=enabled,
            )
        with self.assertRaisesRegex(deliver.DeliverError, "local_origin_url"):
            vm_delivery.select_execution_backend(
                {"deliver_exec_target": "vm", "deliver_origin_url": "/tmp/bare.git"},
                verification_plan=code_plan, remote_cfg=enabled,
            )

    def test_uses_vm_coordinator_slot_policy(self):
        disabled = remote_vm.RemoteVmConfig(enabled=False, project="proj", zone="z", instance="vm")
        enabled = remote_vm.RemoteVmConfig(enabled=True, project="proj", zone="z", instance="vm")
        gh_origin = "https://github.com/kimpossible-TY/demo.git"
        gui_plan = {"verification_specs": [{"role": "gui-background", "strategy": "gui-background"}]}

        self.assertFalse(vm_delivery.uses_vm_coordinator_slot(None, remote_cfg=enabled))
        self.assertFalse(vm_delivery.uses_vm_coordinator_slot(
            {"deliver_mode": False, "deliver_exec_target": "vm", "deliver_origin_url": gh_origin},
            remote_cfg=enabled,
        ))
        self.assertFalse(vm_delivery.uses_vm_coordinator_slot(
            {"deliver_mode": True, "deliver_exec_target": "local", "deliver_origin_url": gh_origin},
            remote_cfg=enabled,
        ))
        self.assertFalse(vm_delivery.uses_vm_coordinator_slot(
            {"deliver_mode": True, "deliver_exec_target": "auto", "deliver_origin_url": gh_origin},
            remote_cfg=disabled,
        ))
        # Misconfigured explicit --vm fails safely to False so _drive_admitted reports the normal error.
        self.assertFalse(vm_delivery.uses_vm_coordinator_slot(
            {"deliver_mode": True, "deliver_exec_target": "vm", "deliver_origin_url": gh_origin},
            remote_cfg=disabled,
        ))
        self.assertFalse(vm_delivery.uses_vm_coordinator_slot(
            {"deliver_mode": True, "deliver_exec_target": "auto", "deliver_origin_url": gh_origin,
             "verification_plan": gui_plan},
            remote_cfg=enabled,
        ))
        self.assertTrue(vm_delivery.uses_vm_coordinator_slot(
            {"deliver_mode": True, "deliver_exec_target": "auto", "deliver_origin_url": gh_origin},
            remote_cfg=enabled,
        ))
        self.assertTrue(vm_delivery.uses_vm_coordinator_slot(
            {"deliver_mode": True, "deliver_exec_target": "vm", "deliver_vm_host": "pinned-vm",
             "deliver_origin_url": gh_origin},
            remote_cfg=disabled,
        ))
        # Never bypass run-slot inside the Linux VM itself.
        with patch.dict(os.environ, {"OMB_VM_CAPACITY": "1"}):
            self.assertFalse(vm_delivery.uses_vm_coordinator_slot(
                {"deliver_mode": True, "deliver_exec_target": "auto", "deliver_origin_url": gh_origin},
                remote_cfg=enabled,
            ))


class DeliverVmLoopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.runner = fixtures.DeliverLoopTests()
        self.runner.setUp()
        fixtures.install_test_reviewer(self.runner)
        self.addCleanup(self.runner.doCleanups)
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db = self.tmp / "state/runner.sqlite3"
        self.opts = ["--db", str(self.db), "--state-dir", str(self.db.parent)]
        self.vm_root = self.tmp / "vm-root"
        self.vm_home = self.tmp / "vm-home"
        self.vm_home.mkdir(parents=True, mode=0o700)
        # Create an executable standalone reviewer checkout in the simulated VM home
        # matching a real Linux VM (uses `codex` from PATH; no OMB_CODEX_BIN override).
        repo_root = Path(__file__).resolve().parents[2]
        reviewer_dst = self.vm_home / ".local/share/omb-runner/reviewer"
        (reviewer_dst / "runner/bin").mkdir(parents=True, mode=0o700)
        (reviewer_dst / "runner/src").symlink_to(repo_root / "runner/src", target_is_directory=True)
        (reviewer_dst / "common-tools").symlink_to(repo_root / "common-tools", target_is_directory=True)
        (reviewer_dst / "model-selector").symlink_to(repo_root / "model-selector", target_is_directory=True)
        vm_entry = reviewer_dst / "runner/bin/omb-runner"
        vm_entry.write_text(
            f"#!{sys.executable} -B\n"
            "import os, sys\n"
            "from unittest.mock import patch\n"
            f"sys.path.insert(0, {str(repo_root / 'runner/src')!r})\n"
            "from omb_runner import cli, cli_runner\n"
            "os.environ.update(OMB_IGNORE_HOST_ENV='1', GIT_ALLOW_PROTOCOL='file', "
            "GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)\n"
            "with patch.object(cli_runner, '_host_memory_pressure_level', return_value=1):\n"
            "    sys.exit(cli.main())\n",
            encoding="utf-8",
        )
        vm_entry.chmod(0o755)
        self.scope = own.Scope(777, 14)

    def _patch_vm_ssh(self, *, worker_env_path: Path | None = None, drop_first_review: bool = False):
        """Route vm_delivery SSH calls to a disposable local subprocess running vm_delivery."""
        state = {"dropped": False}
        worker_script = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from omb_runner import vm_delivery\n"
            "if sys.argv[2] == 'drop':\n"
            "    line = sys.stdin.buffer.readline()\n"
            "    msg = json.loads(line)\n"
            "    if msg.get('observe') is True:\n"
            "        root = Path(os.environ['OMB_VM_DELIVERY_TEST_ROOT'])\n"
            "        print(json.dumps(vm_delivery.supervised(root, msg, -1, lambda x: None)), flush=True)\n"
            "        sys.exit(0)\n"
            "    if 'identity' in msg:\n"
            "        ident = msg['identity']\n"
            "        root = Path(os.environ['OMB_VM_DELIVERY_TEST_ROOT'])\n"
            "        exits = root / 'exits'\n"
            "        exits.mkdir(parents=True, exist_ok=True)\n"
            "        (exits / (ident['unit'] + '.json')).write_text(json.dumps({'identity': ident, 'drained': True}))\n"
            "        print(json.dumps(ident), flush=True)\n"
            "        os.read(0, 1)\n"
            "        sys.exit(9)\n"
            "    print(json.dumps(vm_delivery._dispatch_remote_op(Path(os.environ['OMB_VM_DELIVERY_TEST_ROOT']), msg)), flush=True)\n"
            "    sys.exit(0)\n"
            "vm_delivery._remote_worker_main()\n"
        )
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        remote_env = _make_remote_env(self.vm_root, self.vm_home, self.vm_home / ".local/share/omb-runner/reviewer")
        remote_env["PATH"] = f"{self.vm_home / '.local/bin'}{os.pathsep}{remote_env['PATH']}"
        if worker_env_path is not None:
            # Let the mock codex script record the worker's environment on the VM side.
            self.enterContext(patch.dict(os.environ, MOCK_ENV_DUMP=str(worker_env_path)))
            remote_env["MOCK_ENV_DUMP"] = str(worker_env_path)

        def fake_build_ssh(endpoint):
            mode = "drop" if drop_first_review else "normal"
            return endpoint["host"], [sys.executable, "-I", "-B", "-c", worker_script, src_dir, mode]

        # Wrap subprocess.Popen and subprocess.run inside vm_delivery only so the fake VM
        # subprocess receives our isolated VM env (with GH_TOKEN/GITHUB_TOKEN injected to prove stripping).
        real_popen = subprocess.Popen
        real_run = subprocess.run

        def vm_popen(argv, *args, **kwargs):
            if worker_script in argv:
                kwargs["env"] = dict(remote_env)
            return real_popen(argv, *args, **kwargs)

        def vm_run(argv, *args, **kwargs):
            if isinstance(argv, (list, tuple)) and worker_script in argv:
                kwargs["env"] = dict(remote_env)
            return real_run(argv, *args, **kwargs)

        self.enterContext(patch.object(vm_delivery, "build_worker_ssh_command", side_effect=fake_build_ssh))
        self.enterContext(patch.object(vm_delivery.subprocess, "Popen", side_effect=vm_popen))
        self.enterContext(patch.object(vm_delivery.subprocess, "run", side_effect=vm_run))

    def test_end_to_end_vm_loop_converges_and_isolates_credentials(self):
        gh = fixtures.FakeGitHubFixture(self.tmp)
        cat, readiness = fixtures._write_catalog(self.tmp / "catalog.json")
        # Copy readiness into simulated VM home so remote merge_review finds it too.
        vm_readiness = self.vm_home / "Developer/agent_machinery/model-selector/.state/readiness.local.json"
        vm_readiness.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vm_readiness.write_text(readiness.read_text(encoding="utf-8"), encoding="utf-8")
        vm_readiness.chmod(0o600)

        mode = self.tmp / "mode.json"
        mode.write_text(json.dumps({"fail_until_fixed": True, "touch_control_plane": False}))
        env_dump = self.tmp / "worker-env.json"
        mock_codex = fixtures._write_exec(self.tmp / "model", fixtures._mock_codex_script(mode, env_dump))
        # Expose mock codex on VM PATH as `codex`.
        bin_dir = self.vm_home / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "codex").symlink_to(mock_codex)
        self.enterContext(patch.dict(os.environ, OMB_CODEX_BIN=str(mock_codex)))
        self.enterContext(patch.object(deliver, "github_api", side_effect=gh.fake_github_api))
        push_spy = self.enterContext(patch.object(
            deliver, "_push_commit_to_pr_branch", wraps=deliver._push_commit_to_pr_branch
        ))
        self._patch_vm_ssh(worker_env_path=env_dump)

        rc, out = self.runner._run_cli([
            *self.opts, "deliver", "--run-id", "vm-loop-ok", "--pr", "14",
            "--github-repo", gh.repository, "--origin-url", str(gh.bare),
            "--catalog", str(cat), "--readiness", str(readiness),
            "--vm", "--vm-host", "pinned-vm", "--max-retries", "1",
            "--detached", "--authorize",
        ])
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["state"], "DONE")
        self.assertEqual(out["retry_count"], 1)
        self.assertEqual(push_spy.call_count, 1)

        # Remote worker never received GH_TOKEN / GITHUB_TOKEN.
        recorded_env = json.loads(env_dump.read_text(encoding="utf-8"))
        self.assertNotIn("GH_TOKEN", recorded_env)
        self.assertNotIn("GITHUB_TOKEN", recorded_env)

        # Verify Mac materialized code-review-deep.md and passed its excerpt into fix_feedback.
        with closing(store.connect(self.db)) as conn:
            row = store.load_run(conn, "vm-loop-ok")
        ctx = row["context"]
        self.assertEqual(ctx["trusted_exec_target"], "vm")
        self.assertEqual(ctx["trusted_vm_host"], "pinned-vm")
        self.assertEqual(ctx["deliver_exec_target"], "vm")

        review_dir = self.db.parent / "deliver/vm-loop-ok/reviews"
        reports = list(review_dir.rglob("code-review-deep.md"))
        self.assertTrue(reports, "code-review-deep.md must be materialized locally from VM")

        # Verify PR ownership is cleanly released with 0 remaining remote groups.
        view = self.scope.inspect()
        self.assertEqual(view["remaining_groups"], 0)
        self.assertEqual(view["state"], "released")

    def test_remote_repair_touching_control_plane_pauses_on_mac_for_approval(self):
        gh = fixtures.FakeGitHubFixture(self.tmp)
        initial_head = gh.head_sha()
        cat, readiness = fixtures._write_catalog(self.tmp / "catalog.json")
        vm_readiness = self.vm_home / "Developer/agent_machinery/model-selector/.state/readiness.local.json"
        vm_readiness.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vm_readiness.write_text(readiness.read_text(encoding="utf-8"), encoding="utf-8")
        vm_readiness.chmod(0o600)

        mode = self.tmp / "mode.json"
        mode.write_text(json.dumps({"fail_until_fixed": True, "touch_control_plane": True}))
        env_dump = self.tmp / "worker-env.json"
        mock_codex = fixtures._write_exec(self.tmp / "model", fixtures._mock_codex_script(mode, env_dump))
        bin_dir = self.vm_home / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "codex").symlink_to(mock_codex)
        self.enterContext(patch.dict(os.environ, OMB_CODEX_BIN=str(mock_codex)))
        self.enterContext(patch.object(deliver, "github_api", side_effect=gh.fake_github_api))
        push_spy = self.enterContext(patch.object(
            deliver, "_push_commit_to_pr_branch", wraps=deliver._push_commit_to_pr_branch
        ))
        self._patch_vm_ssh(worker_env_path=env_dump)

        rc, out = self.runner._run_cli([
            *self.opts, "deliver", "--run-id", "vm-loop-cp", "--pr", "14",
            "--github-repo", gh.repository, "--origin-url", str(gh.bare),
            "--catalog", str(cat), "--readiness", str(readiness),
            "--vm", "--vm-host", "pinned-vm", "--max-retries", "1",
            "--detached", "--authorize",
        ])
        self.assertEqual(rc, 11, out)
        self.assertEqual(out["state"], "PAUSED_APPROVAL")
        self.assertEqual(out["pause_reason"], "control_plane_change_requires_approval")
        # Zero pushes occurred before explicit Mac approval.
        self.assertEqual(push_spy.call_count, 0)
        self.assertEqual(gh.head_sha(), initial_head)

        # Explicitly approve on MacBook -> VM runs prepush checks -> Mac pushes -> VM re-reviews -> DONE.
        rc2, out2 = self.runner._run_cli([
            *self.opts, "approve", "--run-id", "vm-loop-cp",
            "--approval-kind", "control_plane", "--note", "Approved control plane update",
            "--detached", "--run-now",
        ])
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(out2["state"], "DONE")
        self.assertEqual(push_spy.call_count, 1)
        self.assertNotEqual(gh.head_sha(), initial_head)

    def test_interrupted_ssh_blocks_takeover_until_reconcile_remote(self):
        gh = fixtures.FakeGitHubFixture(self.tmp)
        cat, readiness = fixtures._write_catalog(self.tmp / "catalog.json")
        mock_codex = fixtures._write_exec(self.tmp / "model", "import sys\nsys.exit(0)\n")
        self.enterContext(patch.dict(os.environ, OMB_CODEX_BIN=str(mock_codex)))
        self.enterContext(patch.object(deliver, "github_api", side_effect=gh.fake_github_api))
        self._patch_vm_ssh(drop_first_review=True)

        # First call drops SSH after remote registration & GO byte.
        rc, out = self.runner._run_cli([
            *self.opts, "deliver", "--run-id", "vm-loop-drop", "--pr", "14",
            "--github-repo", gh.repository, "--origin-url", str(gh.bare),
            "--catalog", str(cat), "--readiness", str(readiness),
            "--vm", "--vm-host", "pinned-vm", "--max-retries", "0",
            "--detached", "--authorize",
        ])
        self.assertEqual(rc, 1, out)
        view = self.scope.inspect()
        self.assertEqual(view["state"], "stopping")
        self.assertTrue(view["cleanup_pending"])
        self.assertEqual(view["remaining_groups"], 1)
        unit = view["groups"][0]["unit"]
        gen = view["generation"]

        # Takeover is blocked until remote exit is confirmed.
        with self.assertRaises(own.OwnershipError):
            with self.scope.claim("other", run_key="k", session="s", takeover=gen):
                self.fail("must not take over before reconcile-remote")

        # Confirm exit receipt via `omb-runner ownership reconcile-remote`.
        rc_rec, rec = self.runner._run_cli([
            *self.opts, "ownership", "reconcile-remote",
            "--repo-id", "777", "--pr", "14",
            "--generation", str(gen), "--operation-id", unit,
            "--vm-host", "pinned-vm",
        ])
        self.assertEqual(rc_rec, 0, rec)
        self.assertEqual(rec, {"state": "stopped", "published": False, "drained": True})
        self.assertEqual(self.scope.inspect()["remaining_groups"], 0)

    def test_merge_tests_log_materialization_and_rewrite(self):
        """Verify remote policy-preflight logs pass strict merge_tests.matches() path/hash checks."""
        run_id = "deliver-mt"
        review_id = "a" * 32
        worker_id = "merge-123"
        directory = (self.db.parent / "deliver" / run_id / "reviews" / review_id).resolve()
        remote_state = "/remote/state"
        remote_checkout = "/remote/checkout"
        log_body = (
            "test_ok (test_experiment_sample.SampleTest.test_ok) ... ok\n"
            "\n"
            "----------------------------------------------------------------------\n"
            "Ran 1 test in 0.001s\n"
            "\n"
            "OK\n"
        ).encode("utf-8")
        cmd = (
            "docker run --rm --init --pull never --network none --read-only --cap-drop ALL "
            "--security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m "
            "--mount \"type=bind,src=$PWD,dst=/candidate,readonly\" -w /candidate/runner "
            "-e HOME=/tmp --label omb-runner.unittest=experiments -e PYTHONPATH=src:test "
            "-e PYTHONDONTWRITEBYTECODE=1 python@sha256:" + "0" * 64 + " python3 -B -m unittest "
            "discover -s test -p 'test_experiment*.py' -v"
        )
        # Verify rewrite helper preserves canonical equality across verifying & verification_results.
        proof = {
            "role": "code-reviewer",
            "verdict": "pass",
            "checked_sha": "c" * 40,
            "review_base_sha": "a" * 40,
            "evidence": [f"{remote_state}/runs/{worker_id}/reports/code-review-deep.md"],
            "findings": [],
            "unverified_items": [],
            "merge_findings_version": 2,
        }
        raw_result = {
            "run_id": worker_id,
            "repo_root": remote_checkout,
            "verification_results": {"code-reviewer": dict(proof)},
            "gate_summary": {
                "passed": True,
                "failures": [],
                "checks": {
                    "verifying": {"code-reviewer": dict(proof)},
                    "verification": [{
                        "command": cmd,
                        "exit_code": 0,
                        "timed_out": False,
                        "log_path": f"{remote_state}/runs/{worker_id}/logs/policy-preflight-1-0.log",
                        "test_log": {
                            "status": "ok",
                            "result": {"format": "unittest", "exit_code": 0, "test_status": "passed", "tests": 1, "counts": {}},
                        },
                    }],
                },
            },
        }
        local_checkout = self.tmp / "cand-ro"
        local_checkout.mkdir()
        artifact = {
            "rel_path": "logs/policy-preflight-1-0.log",
            "sha256": hashlib.sha256(log_body).hexdigest(),
            "content_b64": base64.b64encode(log_body).decode("ascii"),
        }
        expected_log = directory / "runs" / worker_id / "logs/policy-preflight-1-0.log"
        # Populate test_log using real omb-common test-log output matching the materialized path.
        from omb_runner import integrations
        cfg_obj = RunnerConfig.from_env(state_dir=self.db.parent)
        sample_log = self.tmp / "sample-preflight.log"
        sample_log.write_bytes(log_body)
        _, test_log_obj, _ = integrations.test_log_unittest(cfg_obj, str(sample_log), 0)
        test_log_obj["result"]["file"] = str(expected_log)
        raw_result["gate_summary"]["checks"]["verification"][0]["test_log"] = test_log_obj
        with patch.object(vm_delivery, "probe_remote_commits", return_value={"a" * 40, "b" * 40, "c" * 40}), \
             patch.object(vm_delivery, "create_git_bundle_b64", return_value=None), \
             patch.object(vm_delivery, "owned_dispatch", return_value={
                 "exit_code": 0,
                 "result": raw_result,
                 "remote_state_dir": remote_state,
                 "remote_checkout": remote_checkout,
                 "artifacts": [artifact],
             }), \
             patch.object(own, "current", return_value=object()):
            rc, rewritten = vm_delivery.execute_remote_merge_review(
                RunnerConfig.from_env(state_dir=self.db.parent),
                {"repo_root": str(local_checkout)},
                {"deliver_repository": "kimpossible-TY/demo", "deliver_pr": 14, "deliver_objects_dir": str(self.tmp)},
                directory,
                {"base": "a" * 40, "head": "b" * 40, "candidate": "c" * 40, "policy": "d" * 64},
                {},
                {"kind": "ssh_host", "host": "pinned-vm"},
            )
        self.assertEqual(rc, 0)
        expected_log = directory / "runs" / worker_id / "logs/policy-preflight-1-0.log"
        self.assertTrue(expected_log.is_file())
        self.assertEqual(expected_log.read_bytes(), log_body)
        self.assertEqual(rewritten["repo_root"], str(local_checkout.resolve()))
        self.assertEqual(
            rewritten["gate_summary"]["checks"]["verification"][0]["log_path"],
            str(expected_log),
        )
        # Canonical equality invariant between verification_results and gate_summary.checks.verifying.
        self.assertEqual(
            merge_contract.canonical(rewritten["verification_results"]["code-reviewer"]),
            merge_contract.canonical(rewritten["gate_summary"]["checks"]["verifying"]["code-reviewer"]),
        )
        # merge_tests suite validator accepts the materialized remote log path directly.
        suite = merge_tests._suite(
            RunnerConfig.from_env(state_dir=self.db.parent),
            "experiments",
            rewritten["gate_summary"]["checks"]["verification"][0],
        )
        self.assertEqual(suite["tests"], 1)
        self.assertEqual(suite["failures"], 0)

    def test_vm_deliver_does_not_block_on_occupied_local_run_slot(self):
        """A VM-delegated deliver coordinator must not block behind Mac's run-slot-0.lock."""
        gh = fixtures.FakeGitHubFixture(self.tmp)
        cat, readiness = fixtures._write_catalog(self.tmp / "catalog.json")
        vm_readiness = self.vm_home / "Developer/agent_machinery/model-selector/.state/readiness.local.json"
        vm_readiness.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vm_readiness.write_text(readiness.read_text(encoding="utf-8"), encoding="utf-8")
        vm_readiness.chmod(0o600)

        mode = self.tmp / "mode.json"
        mode.write_text(json.dumps({"fail_until_fixed": False, "touch_control_plane": False}))
        env_dump = self.tmp / "worker-env.json"
        mock_codex = fixtures._write_exec(self.tmp / "model", fixtures._mock_codex_script(mode, env_dump))
        bin_dir = self.vm_home / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "codex").symlink_to(mock_codex)
        self.enterContext(patch.dict(os.environ, OMB_CODEX_BIN=str(mock_codex), OMB_MAX_CONCURRENT_RUNS="1"))
        self.enterContext(patch.object(deliver, "github_api", side_effect=gh.fake_github_api))
        self._patch_vm_ssh(worker_env_path=env_dump)

        # Exclusively hold run-slot-0.lock in the shared state_dir (simulating another local run).
        locks_dir = self.db.parent / "locks"
        locks_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        slot0_fd = state_machine._open_run_slot_lock(locks_dir, 0)
        fcntl.flock(slot0_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(os.close, slot0_fd)
        self.addCleanup(fcntl.flock, slot0_fd, fcntl.LOCK_UN)

        with patch.object(
            state_machine, "_acquire_run_slot_lock", wraps=state_machine._acquire_run_slot_lock
        ) as local_slot_spy:
            rc, out = self.runner._run_cli([
                *self.opts, "deliver", "--run-id", "vm-slot-nonblock", "--pr", "14",
                "--github-repo", gh.repository, "--origin-url", str(gh.bare),
                "--catalog", str(cat), "--readiness", str(readiness),
                "--vm", "--vm-host", "pinned-vm", "--max-retries", "0",
                "--detached", "--authorize",
            ])
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["state"], "DONE")
        self.assertEqual(local_slot_spy.call_count, 0)
        self.assertTrue((locks_dir / "vm-deliver-slot-0.lock").is_file())

    def test_auto_deliver_fallback_to_local_acquires_local_run_slot(self):
        """When an auto VM-coordinator run falls back to local steps mid-run, it acquires run-slot-0.lock."""
        gh = fixtures.FakeGitHubFixture(self.tmp)
        cat, readiness = fixtures._write_catalog(self.tmp / "catalog.json")
        mode = self.tmp / "mode.json"
        mode.write_text(json.dumps({"fail_until_fixed": True, "touch_control_plane": False}))
        env_dump = self.tmp / "worker-env.json"
        mock_codex = fixtures._write_exec(self.tmp / "model", fixtures._mock_codex_script(mode, env_dump))
        self.enterContext(patch.dict(os.environ, OMB_CODEX_BIN=str(mock_codex), OMB_MAX_CONCURRENT_RUNS="1"))
        self.enterContext(patch.object(deliver, "github_api", side_effect=gh.fake_github_api))

        # Enable remote.json when _drive_admitted checks uses_vm_coordinator_slot, then simulate
        # remote VM becoming unavailable/falling back during step execution so VERIFYING, EXECUTING,
        # and DELIVER_PREPUSH all fall back to local while holding the VM coordinator slot.
        enabled_cfg = remote_vm.RemoteVmConfig(enabled=True, project="proj", zone="z", instance="vm")
        disabled_cfg = remote_vm.RemoteVmConfig(enabled=False, project="proj", zone="z", instance="vm")
        cfg_state = {"enabled": True}

        def dynamic_remote_cfg():
            return enabled_cfg if cfg_state["enabled"] else disabled_cfg

        real_vm_slot = state_machine._acquire_vm_coordinator_slot_lock

        def vm_slot_then_disable(config, ticket=None):
            cfg_state["enabled"] = False
            return real_vm_slot(config, ticket)

        self.enterContext(patch.object(remote_vm, "load_remote_config", side_effect=dynamic_remote_cfg))
        with patch.object(
            state_machine, "_acquire_vm_coordinator_slot_lock",
            side_effect=vm_slot_then_disable,
        ) as vm_slot_spy, patch.object(
            state_machine, "_acquire_run_slot_lock",
            wraps=state_machine._acquire_run_slot_lock,
        ) as local_slot_spy:
            rc, out = self.runner._run_cli([
                *self.opts, "deliver", "--run-id", "auto-fallback-slot", "--pr", "14",
                "--github-repo", gh.repository, "--origin-url", str(gh.bare),
                "--catalog", str(cat), "--readiness", str(readiness),
                "--max-retries", "1", "--detached", "--authorize",
            ])
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["state"], "DONE")
        self.assertEqual(out["retry_count"], 1)
        self.assertEqual(vm_slot_spy.call_count, 1)
        # Mid-run fallback acquired local run-slot for VERIFYING (x2), EXECUTING, and DELIVER_PREPUSH.
        self.assertEqual(local_slot_spy.call_count, 4)

    def test_remote_merge_review_isolates_state_dir_per_review_id(self):
        """A fresh/adopted review_id gets a clean remote state dir instead of reusing a stale VERIFYING DB."""
        job = self.tmp / "reviews" / ("c" * 40)
        id_a = "1" * 32
        id_b = "2" * 32
        self.assertEqual(vm_delivery._remote_review_state_dir(job, id_a), job / "states" / id_a)
        self.assertEqual(vm_delivery._remote_review_state_dir(job, id_b), job / "states" / id_b)
        self.assertEqual(vm_delivery._remote_review_state_dir(job, None), job / "state")
        with self.assertRaisesRegex(ValueError, "invalid remote review_id"):
            vm_delivery._remote_review_state_dir(job, "../escape")

        # End-to-end: leave a stale VERIFYING review DB under review_id A, then run review_id B.
        gh = fixtures.FakeGitHubFixture(self.tmp)
        cat, readiness = fixtures._write_catalog(self.tmp / "catalog.json")
        vm_readiness = self.vm_home / "Developer/agent_machinery/model-selector/.state/readiness.local.json"
        vm_readiness.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        vm_readiness.write_text(readiness.read_text(encoding="utf-8"), encoding="utf-8")
        vm_readiness.chmod(0o600)

        mode = self.tmp / "mode.json"
        mode.write_text(json.dumps({"fail_until_fixed": False, "touch_control_plane": False}))
        env_dump = self.tmp / "worker-env.json"
        mock_codex = fixtures._write_exec(self.tmp / "model", fixtures._mock_codex_script(mode, env_dump))
        bin_dir = self.vm_home / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "codex").symlink_to(mock_codex)

        base = gh.base_sha()
        head = gh.head_sha()
        candidate = gh.fake_github_api(f"repos/{gh.repository}/pulls/14")["merge_commit_sha"]
        bundle = vm_delivery.create_git_bundle_b64(gh.bare, {"base": base, "head": head, "candidate": candidate})

        # Seed a stale interrupted review DB under id_a for the exact same candidate.
        stale_state = self.vm_root / "reviews" / candidate / "states" / id_a
        stale_state.mkdir(parents=True, mode=0o700, exist_ok=True)
        (stale_state / "review.sqlite3").write_bytes(b"corrupt-or-interrupted-prior-review-db")

        self._patch_vm_ssh(worker_env_path=env_dump)
        local_dir = (self.db.parent / "deliver" / "adopt-iso" / "reviews" / id_b).resolve()
        local_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        local_co = self.tmp / "cand-ro"
        local_co.mkdir()
        with self.scope.claim("adopt-iso", run_key="db/adopt-iso", detached=True):
            with patch.object(vm_delivery, "probe_remote_commits", return_value=set()), \
                 patch.object(vm_delivery, "create_git_bundle_b64", return_value=bundle):
                rc, result = vm_delivery.execute_remote_merge_review(
                    RunnerConfig.from_env(state_dir=self.db.parent),
                    {"repo_root": str(local_co)},
                    {"deliver_repository": gh.repository, "deliver_pr": 14, "deliver_objects_dir": str(gh.bare)},
                    local_dir,
                    {"base": base, "head": head, "candidate": candidate, "policy": "0" * 64},
                    {},
                    {"kind": "ssh_host", "host": "pinned-vm"},
                )
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["state"], "DONE")
        self.assertTrue((self.vm_root / "reviews" / candidate / "states" / id_b / "review.sqlite3").is_file())
        # Verify probe_remote_review_status forwards review_id so paused reviews hit their own state dir.
        rc_st, st = vm_delivery.probe_remote_review_status(
            {"kind": "ssh_host", "host": "pinned-vm"},
            gh.repository, candidate, result["run_id"],
            local_state_dir=local_dir, local_checkout=local_co,
        )
        self.assertEqual(rc_st, 0, st)
        self.assertEqual(st["run_id"], result["run_id"])
        self.assertEqual(st["state"], "DONE")

    def test_vm_admission_holds_shared_lock_and_refreshes_transfer_activity(self):
        """_vm_admission works with user-checkout autostop (without /usr/local/sbin) and blocks LOCK_EX."""
        import shutil
        fake_home = self.tmp / "fake-vm-home"
        src_lib = Path(__file__).resolve().parents[1] / "src/omb_runner"
        dst_lib = fake_home / "Developer/agent_machinery/runner/src/omb_runner"
        dst_lib.mkdir(parents=True, mode=0o700)
        shutil.copy2(src_lib / "machinery_root.py", dst_lib / "machinery_root.py")
        shutil.copy2(src_lib / "state_locks.py", dst_lib / "state_locks.py")
        state_dir = fake_home / "Developer/agent_machinery/runner/state"
        state_dir.mkdir(parents=True, mode=0o700)
        locks_dir = state_dir / "locks"
        locks_dir.mkdir(mode=0o700)
        activity = locks_dir / "transfer.activity"
        activity.write_bytes(b"")
        old_ts = 1_000_000_000
        os.utime(activity, (old_ts, old_ts))

        boot_file = self.tmp / "boot_id"
        boot_file.write_bytes(b"boot-uuid-123\n")

        with patch.object(vm_delivery, "_VM_AUTOSTOP", self.tmp / "missing-autostop"):
            with vm_delivery._vm_admission(home_dir=fake_home, boot_id_path=boot_file):
                # Exclusive lock (like omb-idle-autostop) must be blocked while remote op runs.
                probe_fd = os.open(locks_dir / "admission.lock", os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(probe_fd)
                self.assertGreater(activity.stat().st_mtime, old_ts)
                mid_ts = activity.stat().st_mtime
                os.utime(activity, (old_ts, old_ts))
            # Exit also refreshes transfer.activity so post-op grace window starts fresh.
            self.assertGreater(activity.stat().st_mtime, old_ts)
            self.assertGreaterEqual(activity.stat().st_mtime, mid_ts)

            # After exit, exclusive lock can be acquired again, and shutdown fence blocks new ops.
            fence_fd = os.open(locks_dir / "admission.lock", os.O_RDWR)
            try:
                fcntl.flock(fence_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.pwrite(fence_fd, b"boot-uuid-123\n", 0)
            finally:
                fcntl.flock(fence_fd, fcntl.LOCK_UN)
                os.close(fence_fd)
            with self.assertRaisesRegex(ValueError, "vm_shutdown_pending"):
                with vm_delivery._vm_admission(home_dir=fake_home, boot_id_path=boot_file):
                    self.fail("must refuse when shutdown marker matches current boot")


if __name__ == "__main__":
    unittest.main()
