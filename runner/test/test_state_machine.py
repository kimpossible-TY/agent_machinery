from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import sys
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import harness_data, state_machine, store
from omb_runner.cli import main as runner_main
from omb_runner.config import RunnerConfig

MODEL_SELECTOR_ROOT = Path(os.environ.get("AGENT_MACHINERY_ROOT") or Path(__file__).resolve().parents[2]) / "model-selector"


def _write_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable} -B\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "import unittest\nfrom src.app import add\n\nclass AppTests(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo, check=True)


def _seed_readiness(root: Path, profiles: list[str], *, now: int = 1000) -> Path:
    rpath = root / "readiness.local.json"
    for pid in profiles:
        code = subprocess.run(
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
        assert code.returncode == 0
    return rpath


def _make_decision(complexity=2) -> dict:
    confidence = 0.95 if complexity == 3 else 0.9
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {"type": "score", "score": float(complexity), "confidence": confidence,
                           "probabilities": {str(i): float(i == complexity) for i in range(4)}},
            "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.0}, "confidence": confidence},
        }
    }


def stub_selector(case, *, complexity=2):
    """Use the real routing policy with test inputs and no provider or fixture assignment."""
    with patch.object(sys, "path", [str(MODEL_SELECTOR_ROOT / "src"), *sys.path]):
        from model_selector.core import route
        from model_selector.readiness import resolve_catalog

    def recommend(config, *, task_path, catalog_path, readiness_path, now, **options):
        case.assertFalse(options["decision_file"] or options["live"])
        task = json.loads(Path(task_path).read_text())
        catalog = json.loads(Path(catalog_path).read_text())
        readiness = json.loads(Path(readiness_path).read_text())
        return 0, route(task, resolve_catalog(catalog, readiness, now=now), _make_decision(complexity)), ""

    case.enterContext(patch("omb_runner.integrations.recommend_model", side_effect=recommend))


class StateMachineIntegrationTests(IsolatedRunnerTestCase):
    def test_committed_directory_scopes_and_both_sides_of_moves(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            _init_git_repo(repo)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()
            base = git("rev-parse", "HEAD")
            git("mv", "src/app.py", "src/renamed.py")
            git("commit", "-qm", "rename")
            head = git("rev-parse", "HEAD")
            cfg = RunnerConfig(state_dir=root / "state")
            with closing(store.connect(root / "db" / "runner.sqlite3")) as conn:
                def gate(name, scopes, declared=head):
                    ctx = {
                        "task_snapshot": {"write_paths": scopes, "verification": []},
                        "last_worker_result": {"commit_sha": declared},
                        "require_clean_commit": True,
                    }
                    store.create_run(conn, run_id=name, plan_id="plan", task_id="task",
                                     repo_root=str(repo), base_sha=base, max_retries=0, context=ctx)
                    for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
                        run = store.commit_step(conn, name, next_state=state, reason="fixture",
                                                context=ctx, current_sha=head)
                    state_machine._handle_gating(conn, cfg, run, lambda: 1000)
                    return state_machine.build_summary(conn, name)["gate_summary"]
                for name, scope in (("root", "."), ("sub", "src")):
                    result = gate(name, [scope])
                    self.assertTrue(result["passed"], result)
                    evidence = result["checks"]["verify_files"]["result"]
                    self.assertEqual(evidence["deleted_paths"], ["src/app.py"])
                    self.assertEqual([r["path"] for r in evidence["files"]], ["src/renamed.py"])
                result = gate("outside", ["src/renamed.py"])
                self.assertIn("src/app.py", result["failures"][0]["paths"])
                self.assertEqual(gate("old", ["src"], base)["failures"][0]["reason"], "commit_sha_mismatch_head")
                (repo / "src/renamed.py").write_text("uncommitted\n")
                git("update-index", "--assume-unchanged", "src/renamed.py")
                result = gate("dirty", ["."])
                self.assertFalse(result["passed"])
                self.assertIn("verify_files", [item["gate"] for item in result["failures"]])

    def _run_cli(self, argv, *, now_val=1000):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_main(argv, now_fn=lambda: now_val)
        return code, json.loads(buf.getvalue())

    def _gate_verifier_result(self, root, result, *, verification=None):
        config = RunnerConfig(state_dir=root / "state")
        conn = store.connect(root / "db" / "runner.sqlite3")
        self.addCleanup(conn.close)
        run = store.create_run(
            conn, run_id="gate-test", plan_id="plan", task_id="task",
            repo_root=str(root), base_sha="a" * 40, max_retries=0,
            context={
                "task_snapshot": {"write_paths": [], "verification": verification or []},
                "verification_specs": [{"role": "code-tester", "required": True}],
                "verification_results": {} if result is None else {"code-tester": result},
            }, now=1000,
        )
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
            run = store.commit_step(conn, run["run_id"], next_state=state, reason="fixture", context=run["context"], now=1000)
        with patch.object(state_machine.integrations, "repo_status", return_value=(
            0, {"status": "ok", "result": {"head": run["current_sha"], "dirty": False, "changes": []}}, "",
        )):
            # The fixture uses a synthetic SHA and a non-Git temporary directory.
            with patch.object(state_machine, "_git_name_only_paths", return_value=[]):
                state_machine._handle_gating(conn, config, run, lambda: 1000)
        return state_machine.build_summary(conn, run["run_id"])

    def test_pass_with_unverified_items_is_advisory_and_reaches_done(self):
        with tempfile.TemporaryDirectory() as directory:
            items = ["optional environment tests skipped", "external GUI out of scope"]
            summary = self._gate_verifier_result(Path(directory), {
                "verdict": "pass", "unverified_items": items,
            })
            expected = {"code-tester": items}
            self.assertEqual(summary["state"], "DONE")
            self.assertTrue(summary["gate_summary"]["passed"])
            self.assertEqual(summary["gate_summary"]["failures"], [])
            self.assertEqual(summary["gate_summary"]["checks"]["advisory_unverified"], expected)
            self.assertEqual(summary["gate_summary"]["advisory_unverified"], expected)
            self.assertEqual(summary["advisory_unverified"], expected)

    def test_required_non_pass_or_missing_verifier_still_blocks(self):
        results = [None, {}, {"verdict": "fail"}, {"verdict": "unverified"}, {"verdict": "blocked"}]
        for reason in ("unittest_log_unverified", "tester_modified_product_source",
                       "review_status=incomplete", "egm:comprehension:not_run"):
            results.append({"verdict": "unverified", "unverified_items": [reason]})
        for result in results:
            with self.subTest(result=result), tempfile.TemporaryDirectory() as directory:
                summary = self._gate_verifier_result(Path(directory), result)
                self.assertEqual(summary["state"], "BLOCKED")
                self.assertFalse(summary["gate_summary"]["passed"])
                self.assertEqual(summary["gate_summary"]["failures"][0]["gate"], "verifying")
                self.assertNotIn("advisory_unverified", summary)

    def test_advisory_does_not_bypass_deterministic_unittest_gate(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            state_machine.integrations, "run_verification_command", return_value=(0, False),
        ), patch.object(state_machine.integrations, "test_log_unittest", return_value=(
            1, {"status": "unverified", "result": {"test_status": "unverified"}}, "",
        )):
            summary = self._gate_verifier_result(Path(directory), {
                "verdict": "pass", "unverified_items": ["GUI out of scope"],
            }, verification=["python -m unittest"])
            self.assertEqual(summary["state"], "BLOCKED")
            self.assertEqual(summary["gate_summary"]["failures"][0]["reason"], "unittest_log_unverified")

    def test_unapproved_pause_then_approve_to_done_and_simulation_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["codex-sol-62"])
            decision_path = root / "decision.json"
            decision_path.write_text(json.dumps(_make_decision()), encoding="utf-8")

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "sm-approve-test",
                "project_root": str(repo),
                "goal": "Fix add function",
                "tasks": [{
                    "task_id": "fix-add",
                    "title": "Fix add",
                    "goal": "Return a + b",
                    "depends_on": [],
                    "acceptance": ["add(2, 3) == 5"],
                    "verification": ["python3 -B -m unittest -v test_app.py"],
                    "write_paths": ["src/app.py"],
                    "read_paths": ["test_app.py"],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            mock_codex = _write_exec(
                root / "mock-codex",
                """
import json, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
_ = sys.stdin.read()
Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
subprocess.run(["git", "add", "src/app.py"], check=True)
subprocess.run(["git", "commit", "-q", "-m", "fix add"], check=True)
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
out_path = Path(args[args.index("-o") + 1])
out_path.write_text(json.dumps({
    "status": "completed",
    "changed_files": ["src/app.py"],
    "commit_sha": sha,
    "test_summary": "1 passed",
    "remaining_issues": [],
    "question": None,
}))
print(json.dumps({"type": "thread.started", "thread_id": "thr-1"}))
""",
            )
            env_backup = None
            import os
            env_backup = os.environ.get("OMB_CODEX_BIN")
            os.environ["OMB_CODEX_BIN"] = mock_codex
            try:
                sel_state = root / "selector.sqlite3"
                db_path = root / "runner.sqlite3"
                sdir = root / "rstate"

                # 1. Simulation decision without --dry-run MUST block before running worker CLI.
                code_blk, res_blk = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "fix-add", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(sel_state),
                    "--decision-file", str(decision_path), "--authorize", "--run-id", "run-sim-block",
                ])
                self.assertEqual(code_blk, 1)
                self.assertEqual(res_blk["state"], "BLOCKED")

                # 2. With --dry-run, pauses safely at PAUSED_APPROVAL (dry_run_ready) without running worker.
                code_dry, res_dry = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "fix-add", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(sel_state),
                    "--decision-file", str(decision_path), "--dry-run", "--run-id", "run-dry-1",
                ])
                self.assertEqual(code_dry, 11)
                self.assertEqual(res_dry["state"], "PAUSED_APPROVAL")
                self.assertEqual(res_dry["pause_reason"], "dry_run_ready")

                # Approval cannot convert a simulation into a worker assignment.
                opts = ["--db", str(db_path), "--state-dir", str(sdir)]
                with patch.object(state_machine, "run_cli", side_effect=AssertionError("unexpected worker")):
                    for extra in ([], ["--run-now"]):
                        code, result = self._run_cli([*opts, "approve", "--run-id", "run-dry-1", *extra])
                        self.assertEqual(code, 2, result)
                        self.assertIn("simulation_assignment", result["error"])
                with closing(store.connect(db_path)) as conn:
                    paused = store.load_run(conn, "run-dry-1")
                    self.assertEqual(paused["state"], "PAUSED_APPROVAL")
                    self.assertFalse(paused["authorized"])
                    self.assertTrue(paused["context"]["selection_simulated"])
                    self.assertFalse(any(a["step_name"] == "exec" for a in store.list_step_attempts(conn, "run-dry-1")))
                    self.assertFalse(conn.execute("SELECT 1 FROM resource_leases").fetchone())
                    # A cached fixture on an older run may only be identifiable from its attempt.
                    del paused["context"]["selection_simulated"], paused["context"]["decision_file"]
                    self.assertTrue(state_machine._simulation_pending(conn, paused))
                # A new explicit assignment can still be approved normally.
                plan = json.loads(plan_path.read_text())
                plan["tasks"][0]["requested_profile"] = "codex-sol-62"
                plan_path.write_text(json.dumps(plan))
                code, fresh = self._run_cli([*opts, "start", "--plan", str(plan_path), "--task-id", "fix-add",
                    "--repo", str(repo), "--readiness", str(rpath), "--selector-state", str(sel_state),
                    "--dry-run", "--run-id", "run-real"])
                self.assertEqual(code, 11, fresh)
                code_done, res_done = self._run_cli([*opts, "approve", "--run-id", "run-real", "--run-now"])
                self.assertEqual(code_done, 0, msg=res_done)
                self.assertEqual(res_done["state"], "DONE")
                self.assertTrue(res_done["gate_summary"]["passed"])
            finally:
                if env_backup is None:
                    os.environ.pop("OMB_CODEX_BIN", None)
                else:
                    os.environ["OMB_CODEX_BIN"] = env_backup

    def test_fix_loop_resumes_worker_session_and_max_retries_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"])

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "sm-fixloop-test",
                "project_root": str(repo),
                "goal": "Fix add with gate retry",
                "tasks": [
                    {
                        "task_id": "t-fix",
                        "title": "Fix add",
                        "goal": "Return a + b",
                        "depends_on": [],
                        "acceptance": ["add(2, 3) == 5"],
                        "verification": ["python3 -B -m unittest -v test_app.py"],
                        "write_paths": ["src/app.py"],
                        "read_paths": ["test_app.py"],
                        "resources": [],
                        "required_tools": ["repository", "shell"],
                        "environment": "local",
                        "requested_profile": "agy-neon-high",
                        "role": "worker",
                    },
                    {
                        "task_id": "t-always-fail",
                        "title": "Out-of-scope writer",
                        "goal": "Always touches unexpected file",
                        "depends_on": [],
                        "acceptance": ["passes"],
                        "verification": ["true"],
                        "write_paths": ["src/app.py"],
                        "read_paths": [],
                        "resources": [],
                        "required_tools": ["repository", "shell"],
                        "environment": "local",
                        "requested_profile": "agy-neon-high",
                        "role": "worker",
                    },
                ],
            }), encoding="utf-8")

            calls_log = root / "agy_calls.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "") or sys.stdin.read()
with open({str(calls_log)!r}, "a") as f:
    f.write(json.dumps({{"args": args, "prompt": prompt}}) + "\\n")
if "touches unexpected file" in prompt or Path("unexpected.txt").exists():
    Path("unexpected.txt").write_text("bad\\n", encoding="utf-8")
elif "--conversation" not in args:
    # First attempt leaves bug intact -> gate unittest fails!
    Path("src/app.py").write_text("def add(a, b):\\n    return a * b\\n", encoding="utf-8")
else:
    # Second attempt (resumed with --conversation) fixes bug!
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
print(json.dumps({{
    "conversation_id": "conv-agy-fix-1",
    "structured_output": {{
        "status": "completed",
        "changed_files": ["src/app.py"],
        "commit_sha": None,
        "test_summary": "ran",
        "remaining_issues": [],
        "question": None,
    }},
}}))
""",
            )
            import os
            env_backup = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sel_state = root / "selector.sqlite3"
                db_path = root / "runner.sqlite3"
                sdir = root / "rstate"

                # 1. Fails gate on attempt 1 -> FIX_LOOP -> resumes --conversation -> DONE on retry 1.
                code_ok, res_ok = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t-fix", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(sel_state),
                    "--authorize", "--max-retries", "2", "--run-id", "run-fix-1",
                ])
                self.assertEqual(code_ok, 0, msg=res_ok)
                self.assertEqual(res_ok["state"], "DONE")
                self.assertEqual(res_ok["retry_count"], 1)
                with closing(store.connect(db_path)) as db:
                    stream = list(harness_data.events(db, run_id="run-fix-1"))
                self.assertEqual(stream[0]["data"]["selection_request"]["profile"], "agy-neon-high")
                self.assertFalse(stream[0]["data"]["selection_request"]["live_requested"])
                steps = [a for e in stream for a in e["data"].get("attempts", [])]
                workers = [a for a in steps if a["step"] == "exec"]
                self.assertEqual([a["role"] for a in workers], ["implementation", "repair"])
                self.assertEqual([a["requests"][0]["resumed"] for a in workers], [False, True])
                self.assertTrue(all(a["requests"][0]["usage"] is None for a in workers))
                self.assertEqual([a["gate_passed"] for a in steps if a["role"] == "gate"], [False, True])
                self.assertEqual(stream[-1]["data"]["state"], "DONE")
                self.assertNotIn("conv-agy-fix-1", json.dumps(stream))

                calls = [json.loads(line) for line in calls_log.read_text().splitlines()]
                self.assertEqual(len(calls), 2)
                self.assertNotIn("--conversation", calls[0]["args"])
                self.assertIn("--conversation", calls[1]["args"])
                self.assertIn("conv-agy-fix-1", calls[1]["args"])
                self.assertIn("verification_command_failed", calls[1]["prompt"])

                # 2. Out-of-scope file modification exceeds max_retries=1 -> BLOCKED.
                code_blk, res_blk = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t-always-fail", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(sel_state),
                    "--authorize", "--max-retries", "1", "--run-id", "run-scope-block",
                ])
                self.assertEqual(code_blk, 1, msg=res_blk)
                self.assertEqual(res_blk["state"], "BLOCKED")
                self.assertEqual(res_blk["retry_count"], 1)
                self.assertEqual(res_blk["gate_summary"]["failures"][0]["reason"], "unexpected_modified_paths")
            finally:
                if env_backup is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = env_backup


if __name__ == "__main__":
    unittest.main()
