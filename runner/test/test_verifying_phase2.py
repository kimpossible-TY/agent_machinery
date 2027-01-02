from contextlib import closing, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import sys
import unittest
from runner_test_case import IsolatedRunnerTestCase

from omb_runner import integrations, store
from omb_runner.cli import main as runner_main


MODEL_SELECTOR_ROOT = Path(__file__).resolve().parents[2] / "model-selector"


def _write_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable} -B\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "a.txt").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo, check=True)


def _seed_readiness(root: Path, profiles: list[str], *, now: int = 1000) -> Path:
    rpath = root / "readiness.local.json"
    for pid in profiles:
        subprocess.run(
            [
                sys.executable, "-B", "-m", "model_selector.cli",
                "update-readiness", "--readiness", str(rpath),
                "--event", "set-availability", "--profile", pid,
                "--availability", "available", "--verified-by", "operator",
                "--now", str(now),
            ],
            cwd=MODEL_SELECTOR_ROOT,
            env={"PYTHONPATH": str(MODEL_SELECTOR_ROOT / "src"), "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True, check=True,
        )
    return rpath


class Phase2AndPhase3Tests(IsolatedRunnerTestCase):
    def _run_cli(self, argv, *, now_val=1000):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_main(argv, now_fn=lambda: now_val)
        return code, json.loads(buf.getvalue())

    def test_parallel_readonly_verifiers_run_concurrently_and_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "p2-parallel",
                "project_root": str(repo),
                "goal": "Update a.txt and verify in parallel",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Task 1",
                    "goal": "Write ok to a.txt",
                    "depends_on": [],
                    "acceptance": ["a.txt contains ok"],
                    "verification": ["grep -q ok a.txt"],
                    "write_paths": ["a.txt"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            calls_log = root / "agy_calls.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys, time
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "") or sys.stdin.read()
mode = args[args.index("--mode") + 1]
t0 = time.monotonic()
if "검수 역할(role):" in prompt:
    role = prompt.splitlines()[0].split(":", 1)[1].strip()
    time.sleep(0.25)
    t1 = time.monotonic()
    with open({str(calls_log)!r}, "a") as f:
        f.write(json.dumps({{"kind": "verifier", "role": role, "mode": mode, "t0": t0, "t1": t1}}) + "\\n")
    print(json.dumps({{
        "conversation_id": f"conv-{{role}}",
        "structured_output": {{
            "role": role,
            "verdict": "pass",
            "findings": [],
            "checked_sha": None,
            "evidence": [f"checked:{{role}}"],
            "unverified_items": [],
            "next_action": None,
        }},
    }}))
else:
    Path("a.txt").write_text("ok\\n", encoding="utf-8")
    with open({str(calls_log)!r}, "a") as f:
        f.write(json.dumps({{"kind": "worker", "mode": mode, "t0": t0}}) + "\\n")
    print(json.dumps({{
        "conversation_id": "conv-worker",
        "structured_output": {{
            "status": "completed",
            "changed_files": ["a.txt"],
            "commit_sha": None,
            "test_summary": "ok",
            "remaining_issues": [],
            "question": None,
        }},
    }}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            old_max_par = os.environ.get("OMB_MAX_PARALLEL_VERIFIERS")
            old_ser_qg = os.environ.get("OMB_SERIALIZED_QUOTA_GROUPS")
            os.environ["OMB_AGY_BIN"] = mock_agy
            os.environ["OMB_MAX_PARALLEL_VERIFIERS"] = "3"
            os.environ["OMB_SERIALIZED_QUOTA_GROUPS"] = ""
            try:
                t_start = time.monotonic()
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(root / "rstate"),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-role", "code-reviewer", "--verify-role", "code-tester", "--verify-role", "docs-auditor",
                    "--authorize", "--run-id", "run-par",
                ])
                elapsed = time.monotonic() - t_start
                self.assertEqual(code, 0, msg=res)
                self.assertEqual(res["state"], "DONE")
                self.assertEqual(set(res["verification_results"].keys()), {"code-reviewer", "code-tester", "docs-auditor"})

                calls = [json.loads(l) for l in calls_log.read_text().splitlines()]
                vcalls = [c for c in calls if c["kind"] == "verifier"]
                self.assertEqual(len(vcalls), 3)
                for vc in vcalls:
                    self.assertEqual(vc["mode"], "plan")
                # Concurrent overlap: 3 x 0.25s slept in parallel -> span between earliest start and latest end < 0.65s
                v_span = max(c["t1"] for c in vcalls) - min(c["t0"] for c in vcalls)
                self.assertLess(v_span, 0.65, msg=f"verifiers did not overlap (span={v_span:.3f}s, total={elapsed:.3f}s)")
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy
                if old_max_par is None:
                    os.environ.pop("OMB_MAX_PARALLEL_VERIFIERS", None)
                else:
                    os.environ["OMB_MAX_PARALLEL_VERIFIERS"] = old_max_par
                if old_ser_qg is None:
                    os.environ.pop("OMB_SERIALIZED_QUOTA_GROUPS", None)
                else:
                    os.environ["OMB_SERIALIZED_QUOTA_GROUPS"] = old_ser_qg

    def test_resource_scoped_verifier_conflict_preserves_passed_verifiers(self):
        self._run_resource_case(shared=False)

    def test_local_verifier_retains_shared_task_lease_through_gating(self):
        self._run_resource_case(shared=True)

    def _run_resource_case(self, *, shared):
        from unittest.mock import patch
        from omb_runner import state_machine

        task_resources = ["app:shared"] if shared else []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "p2-lease",
                "project_root": str(repo),
                "goal": "Verify with resource lock",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Task 1",
                    "goal": "Write ok to a.txt",
                    "depends_on": [],
                    "acceptance": ["a.txt contains ok"],
                    "verification": ["grep -q ok a.txt"],
                    "write_paths": ["a.txt"],
                    "read_paths": [],
                    "resources": task_resources,
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            verify_spec_path = root / "verify-spec.json"
            verify_spec_path.write_text(json.dumps([
                {"role": "code-reviewer", "read_only": True, "resources": []},
                {"role": "dogfood-eater", "read_only": False, "resources": ["app:lagrangian", *task_resources]},
            ]), encoding="utf-8")

            calls_log = root / "calls.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "") or sys.stdin.read()
mode = args[args.index("--mode") + 1]
if "검수 역할(role):" in prompt:
    role = prompt.splitlines()[0].split(":", 1)[1].strip()
    with open({str(calls_log)!r}, "a") as f:
        f.write(json.dumps({{"role": role, "mode": mode}}) + "\\n")
    print(json.dumps({{
        "conversation_id": f"conv-{{role}}",
        "structured_output": {{
            "role": role,
            "verdict": "pass",
            "findings": [],
            "checked_sha": None,
            "evidence": ["ok"],
            "unverified_items": [],
            "next_action": None,
        }},
    }}))
else:
    Path("a.txt").write_text("ok\\n", encoding="utf-8")
    with open({str(calls_log)!r}, "a") as f:
        f.write(json.dumps({{"role": "worker", "mode": mode}}) + "\\n")
    print(json.dumps({{
        "conversation_id": "conv-w",
        "structured_output": {{
            "status": "completed",
            "changed_files": ["a.txt"],
            "commit_sha": None,
            "test_summary": "ok",
            "remaining_issues": [],
            "question": None,
        }},
    }}))
""",
            )
            db_path = root / "runner.sqlite3"
            # Pre-seed another run holding res:app:lagrangian
            with closing(store.connect(db_path)) as conn:
                store.create_run(
                    conn, run_id="holder", plan_id="other", task_id="other",
                    repo_root=str(repo), base_sha="abc", context={}, authorized=True, now=1000,
                )
                ok, _ = store.acquire_leases(
                    conn, run_id="holder", owner_step="EXECUTING",
                    resource_keys=["res:app:lagrangian"], now=1000, ttl_sec=500,
                )
                self.assertTrue(ok)

            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                code_p, res_p = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(root / "rstate"),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-spec", str(verify_spec_path), "--authorize", "--run-id", "run-res",
                ], now_val=1050)
                self.assertEqual(code_p, 11, msg=res_p)
                self.assertEqual(res_p["state"], "PAUSED_APPROVAL")
                self.assertEqual(res_p["pause_reason"], "verifier_resource_conflict")
                self.assertIn("code-reviewer", res_p["verification_results"])

                # Release holder's lease, then approve --run-now -> ONLY dogfood-eater runs!
                with closing(store.connect(db_path)) as conn:
                    store.release_run_leases(conn, "holder")

                available = {}
                gate = state_machine.HANDLERS["GATING"]

                def probe(conn, config, run, now_fn):
                    # A competing task can take the verifier-only lease, but
                    # the task's own resources stay exclusive until DONE.
                    with closing(store.connect(db_path)) as other:
                        for key in ("app:lagrangian", "app:shared"):
                            available[key], _ = store.acquire_leases(
                                other, run_id="holder", owner_step="EXECUTING",
                                resource_keys=[f"res:{key}"], now=1060,
                            )
                        store.release_run_leases(other, "holder")
                    return gate(conn, config, run, now_fn)

                with patch.dict(state_machine.HANDLERS, GATING=probe), patch.dict(os.environ, OMB_VM_CAPACITY="0"):
                    code_ok, res_ok = self._run_cli([
                        "--db", str(db_path), "--state-dir", str(root / "rstate"),
                        "approve", "--run-id", "run-res", "--run-now",
                    ], now_val=1060)
                self.assertEqual(code_ok, 0, msg=res_ok)
                self.assertEqual(res_ok["state"], "DONE")
                self.assertEqual(available, {"app:lagrangian": True, "app:shared": not shared})
                calls = [json.loads(l) for l in calls_log.read_text().splitlines()]
                self.assertEqual(calls, [
                    {"role": "worker", "mode": "accept-edits"},
                    {"role": "code-reviewer", "mode": "plan"},
                    {"role": "dogfood-eater", "mode": "accept-edits"},
                ])
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_verifier_fail_triggers_fix_loop_and_clears_stale_results(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "p2-vfail",
                "project_root": str(repo),
                "goal": "Fix until reviewer passes",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Task 1",
                    "goal": "Write ok to a.txt",
                    "depends_on": [],
                    "acceptance": ["a.txt contains ok"],
                    "verification": ["grep -q ok a.txt"],
                    "write_paths": ["a.txt"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            count_file = root / "review_count.txt"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "") or sys.stdin.read()
if "검수 역할(role):" in prompt:
    cf = Path({str(count_file)!r})
    n = int(cf.read_text()) + 1 if cf.exists() else 1
    cf.write_text(str(n))
    verdict = "fail" if n == 1 else "pass"
    findings = ["missing edge check"] if n == 1 else []
    print(json.dumps({{
        "conversation_id": f"conv-rev-{{n}}",
        "structured_output": {{
            "role": "code-reviewer",
            "verdict": verdict,
            "findings": findings,
            "checked_sha": None,
            "evidence": ["reviewed"],
            "unverified_items": [],
            "next_action": "fix" if n == 1 else None,
        }},
    }}))
else:
    Path("a.txt").write_text("ok\\n", encoding="utf-8")
    print(json.dumps({{
        "conversation_id": "conv-w",
        "structured_output": {{
            "status": "completed",
            "changed_files": ["a.txt"],
            "commit_sha": None,
            "test_summary": "ok",
            "remaining_issues": [],
            "question": None,
        }},
    }}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(root / "rstate"),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-role", "code-reviewer", "--authorize", "--max-retries", "2", "--run-id", "run-vf",
                ])
                self.assertEqual(code, 0, msg=res)
                self.assertEqual(res["state"], "DONE")
                self.assertEqual(res["retry_count"], 1)
                self.assertEqual(int(count_file.read_text()), 2)
                self.assertEqual(res["verification_results"]["code-reviewer"]["verdict"], "pass")
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_verifier_429_pauses_and_resumes_into_verifying_without_rerunning_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "p2-v429",
                "project_root": str(repo),
                "goal": "Verify 429 resume",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Task 1",
                    "goal": "Write ok to a.txt",
                    "depends_on": [],
                    "acceptance": ["a.txt contains ok"],
                    "verification": ["grep -q ok a.txt"],
                    "write_paths": ["a.txt"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            worker_calls = root / "worker_calls.txt"
            recover_flag = root / "verifier_ok"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "") or sys.stdin.read()
if "검수 역할(role):" in prompt:
    if not Path({str(recover_flag)!r}).exists():
        sys.stderr.write("429 quota exceeded. Retry-After: 200\\n")
        sys.exit(1)
    print(json.dumps({{
        "conversation_id": "conv-v-ok",
        "structured_output": {{
            "role": "code-reviewer",
            "verdict": "pass",
            "findings": [],
            "checked_sha": None,
            "evidence": ["ok"],
            "unverified_items": [],
            "next_action": None,
        }},
    }}))
else:
    wc = Path({str(worker_calls)!r})
    wc.write_text((wc.read_text() if wc.exists() else "") + "w\\n")
    Path("a.txt").write_text("ok\\n", encoding="utf-8")
    print(json.dumps({{
        "conversation_id": "conv-w",
        "structured_output": {{
            "status": "completed",
            "changed_files": ["a.txt"],
            "commit_sha": None,
            "test_summary": "ok",
            "remaining_issues": [],
            "question": None,
        }},
    }}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                db_path = root / "runner.sqlite3"
                sdir = root / "rstate"
                c_p, r_p = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-role", "code-reviewer", "--authorize", "--run-id", "run-v429",
                ], now_val=1000)
                self.assertEqual(c_p, 10, msg=r_p)
                self.assertEqual(r_p["state"], "PAUSED_QUOTA")
                self.assertEqual(r_p["resume_after"], 1200)
                self.assertEqual(len(worker_calls.read_text().splitlines()), 1)

                recover_flag.write_text("1\n", encoding="utf-8")
                c_res, r_res = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "resume", "--due",
                ], now_val=1300)
                self.assertEqual(c_res, 0)
                self.assertEqual(r_res["resumed_count"], 1)
                self.assertEqual(r_res["runs"][0]["state"], "DONE")
                # Worker must NOT have been re-run!
                self.assertEqual(len(worker_calls.read_text().splitlines()), 1)
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_pm_packet_gate_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            task = {
                "task_id": "t1",
                "title": "Task 1",
                "goal": "Write ok to a.txt",
                "depends_on": [],
                "acceptance": ["a.txt contains ok"],
                "verification": ["grep -q ok a.txt"],
                "write_paths": ["a.txt"],
                "read_paths": [],
                "resources": [],
                "required_tools": ["repository", "shell"],
                "environment": "local",
                "requested_profile": "agy-neon-high",
                "role": "worker",
            }
            plan = {
                "schema_version": 1,
                "plan_id": "p2-pmpacket",
                "project_root": str(repo),
                "goal": "Verify pm-packet gate",
                "tasks": [task],
            }
            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")

            sel_in = integrations.build_selector_input(plan, task)
            handoff_path = root / "handoff.json"
            handoff_path.write_text(json.dumps({
                "schema_version": 1,
                "source_of_state": "beads",
                "plan_id": plan["plan_id"],
                "project_root": str(repo),
                "execution_authorized": False,
                "waves": [["t1"]],
                "tasks": [{
                    "task_id": "t1",
                    "bead_id": "plan-bead-1",
                    "status": "open",
                    "ready_snapshot": True,
                    "selector_input": sel_in,
                    "depends_on": [],
                    "role": "worker",
                    "write_paths": ["a.txt"],
                    "read_paths": [],
                    "resources": [],
                    "verification": ["grep -q ok a.txt"],
                }],
            }), encoding="utf-8")

            results_ok = root / "results_ok.json"
            results_ok.write_text(json.dumps([{
                "task_id": sel_in["task_id"],
                "policy_version": "2",
                "catalog_version": "test",
                "status": "assigned",
                "selection": {
                    "id": "agy-neon-high",
                    "executor": "agy",
                    "model": "gemini-4-neon-high",
                    "effort": "high",
                    "environment": "local",
                    "quota_group": "google-primary",
                },
                "fallbacks": [],
                "reason_codes": ["user_selected_profile"],
                "execution_authorized": False,
            }]), encoding="utf-8")

            results_bad = root / "results_bad.json"
            results_bad.write_text(json.dumps([{
                "task_id": sel_in["task_id"],
                "status": "assigned",
                "selection": {
                    "id": "agy-neon-high",
                    "executor": "agy",
                    "model": "gemini-4-neon-high",
                    "effort": "high",
                    "environment": "local",
                    "quota_group": "google-primary",
                },
                "execution_authorized": True,
            }]), encoding="utf-8")

            mock_agy = _write_exec(
                root / "mock-agy",
                """
import json, sys
from pathlib import Path
_ = sys.stdin.read()
Path("a.txt").write_text("ok\\n", encoding="utf-8")
print(json.dumps({
    "conversation_id": "conv-pm",
    "structured_output": {
        "status": "completed",
        "changed_files": ["a.txt"],
        "commit_sha": None,
        "test_summary": "ok",
        "remaining_issues": [],
        "question": None,
    },
}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                db_path = root / "runner.sqlite3"
                sdir = root / "rstate"
                c_ok, r_ok = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--handoff", str(handoff_path), "--selector-results", str(results_ok),
                    "--authorize", "--run-id", "run-pm-ok",
                ])
                self.assertEqual(c_ok, 0, msg=r_ok)
                self.assertEqual(r_ok["state"], "DONE")
                self.assertIn("pm_packet", r_ok["gate_summary"]["checks"])

                c_bad, r_bad = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--handoff", str(handoff_path), "--selector-results", str(results_bad),
                    "--authorize", "--max-retries", "0", "--run-id", "run-pm-bad",
                ])
                self.assertEqual(c_bad, 1, msg=r_bad)
                self.assertEqual(r_bad["state"], "BLOCKED")
                self.assertEqual(r_bad["gate_summary"]["failures"][0]["gate"], "pm_packet")
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_resume_due_continues_after_changed_checkout(self):
        from unittest.mock import patch
        from omb_runner import state_machine as sm

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            before = sm._coding_checkpoint(str(repo))
            (repo / "a.txt").write_text("changed during cooldown")
            state = root / "state"
            database = state / "runner.sqlite3"
            with closing(store.connect(database)) as conn:
                for now, rid in enumerate(("stale", "ready"), 1):
                    ctx = {"task_snapshot": {"write_paths": ["a.txt"], "resources": []},
                           "paused_from_state": "EXECUTING",
                           "coding_checkpoint": before if rid == "stale" else sm._coding_checkpoint(str(repo))}
                    store.create_run(conn, run_id=rid, plan_id="p", task_id=rid, repo_root=str(repo),
                                     base_sha=before["head"], context=ctx, authorized=True, now=now)
                    for step in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "PAUSED_QUOTA"):
                        store.commit_step(conn, rid, next_state=step, reason="fixture", context=ctx, now=now)

            def advance(next_state):
                def handle(conn, config, run, now_fn):
                    store.commit_step(conn, run["run_id"], next_state=next_state, reason="fixture",
                                      context=run["context"], now=now_fn())
                return handle

            with patch.dict(sm.HANDLERS, EXECUTING=advance("GATING"), GATING=advance("DONE")):
                code, result = self._run_cli(["--db", str(database), "--state-dir", str(state), "resume", "--due"])
            self.assertEqual((code, result["status"]), (2, "error"))
            self.assertEqual(result["error"], "coding_checkout_changed_during_quota_pause")
            with closing(store.connect(database)) as conn:
                self.assertEqual(store.load_run(conn, "stale")["state"], "PAUSED_QUOTA")
                self.assertEqual(store.load_run(conn, "ready")["state"], "DONE")
            self.assertEqual(result["errors"], [{"run_id": "stale", "error": result["error"]}])
            self.assertEqual(result["resumed_count"], 1)
            self.assertEqual([r["run_id"] for r in result["runs"]], ["ready"])

    def test_resume_due_no_db_and_lock_skip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdir = root / "rstate"
            db_path = sdir / "runner.sqlite3"

            # 1. Missing DB returns status=no_db without creating DB file.
            c_nodb, r_nodb = self._run_cli(["--db", str(db_path), "--state-dir", str(sdir), "resume", "--due"])
            self.assertEqual(c_nodb, 0)
            self.assertEqual(r_nodb["status"], "no_db")
            self.assertFalse(db_path.exists())

            # 2. Create DB, hold resume-due.lock -> skipped_locked.
            with closing(store.connect(db_path)):
                pass
            lock_path = sdir / "resume-due.lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                c_lock, r_lock = self._run_cli(["--db", str(db_path), "--state-dir", str(sdir), "resume", "--due"])
                self.assertEqual(c_lock, 0)
                self.assertEqual(r_lock["status"], "skipped_locked")
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)


if __name__ == "__main__":
    unittest.main()
