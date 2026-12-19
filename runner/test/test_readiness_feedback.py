from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import sys
import unittest

from omb_runner.cli import main as runner_main
from omb_runner.config import HUB_ROOT

MODEL_SELECTOR_ROOT = Path(os.environ.get("AGENT_MACHINERY_ROOT") or HUB_ROOT) / "model-selector"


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


class ReadinessFeedbackTests(unittest.TestCase):
    def _run_cli(self, argv, *, now_val=1000):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_main(argv, now_fn=lambda: now_val)
        return code, json.loads(buf.getvalue())

    def test_429_updates_readiness_skips_same_quota_group_and_teaches_next_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            # Catalog has codex-sol-62, codex-sol-62-deep (both chatgpt-primary) and agy-neon-high (google-primary).
            rpath = _seed_readiness(root, ["codex-sol-62", "codex-sol-62-deep", "agy-neon-high", "agy-neon-xhigh"], now=1000)

            decision_path = root / "decision.json"
            decision_path.write_text(json.dumps({
                "answers": {
                    "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
                    "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                    "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0.0, "1": 0.0, "2": 1.0, "3": 0.0}, "confidence": 0.9},
                    "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.0}, "confidence": 0.9},
                }
            }), encoding="utf-8")

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "readiness-feedback-plan",
                "project_root": str(repo),
                "goal": "Test 429 feedback across tasks",
                "tasks": [
                    {
                        "task_id": "t1",
                        "title": "Task 1",
                        "goal": "Update a.txt",
                        "depends_on": [],
                        "acceptance": ["a.txt updated"],
                        "verification": ["grep -q done a.txt"],
                        "write_paths": ["a.txt"],
                        "read_paths": [],
                        "resources": [],
                        "required_tools": ["repository", "shell"],
                        "environment": "local",
                        "preference": "quality",
                        "role": "worker",
                    },
                    {
                        "task_id": "t2",
                        "title": "Task 2",
                        "goal": "Update a.txt again",
                        "depends_on": ["t1"],
                        "acceptance": ["a.txt still done"],
                        "verification": ["grep -q done a.txt"],
                        "write_paths": ["a.txt"],
                        "read_paths": [],
                        "resources": [],
                        "required_tools": ["repository", "shell"],
                        "environment": "local",
                        "preference": "quality",
                        "role": "worker",
                    },
                ],
            }), encoding="utf-8")

            codex_calls = root / "codex_calls.txt"
            agy_calls = root / "agy_calls.txt"
            mock_codex = _write_exec(
                root / "mock-codex",
                f"""
import sys
with open({str(codex_calls)!r}, "a") as f:
    f.write("called\\n")
sys.stderr.write("HTTP 429 rate limit exceeded. Retry-After: 500\\n")
sys.exit(1)
""",
            )
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
_ = sys.stdin.read()
with open({str(agy_calls)!r}, "a") as f:
    f.write(sys.argv[sys.argv.index("--model") + 1] + "\\n")
Path("a.txt").write_text("done\\n", encoding="utf-8")
print(json.dumps({{
    "conversation_id": "conv-agy-fb",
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

            old_codex = os.environ.get("OMB_CODEX_BIN")
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_CODEX_BIN"] = mock_codex
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sel_state = root / "selector.sqlite3"
                db_path = root / "runner.sqlite3"
                sdir = root / "rstate"

                # Task 1: selector picks codex-sol-62 (quality), hits 429, skips codex-sol-62-deep (same chatgpt-primary),
                # falls back to agy-neon-high, updates readiness.local.json, and reaches DONE!
                c1, r1 = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(sel_state),
                    "--decision-file", str(decision_path), "--dry-run", "--run-id", "run-t1",
                ], now_val=1000)
                self.assertEqual(c1, 11)
                # Another run invalidates the leading Google fallback after this snapshot.
                data = json.loads(rpath.read_text())
                data["profiles"]["agy-neon-high"]["availability"] = "unavailable"
                rpath.write_text(json.dumps(data))
                # Approve and execute Task 1
                c1_exec, r1_exec = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "approve", "--run-id", "run-t1", "--run-now",
                ], now_val=1000)
                self.assertEqual(c1_exec, 0, msg=r1_exec)
                self.assertEqual(r1_exec["state"], "DONE")
                self.assertEqual(r1_exec["last_attempt"]["executor"], "omb-common")
                # codex was called ONLY ONCE (codex-sol-62-deep in same quota_group was skipped!)
                self.assertEqual(len(codex_calls.read_text().splitlines()), 1)
                self.assertEqual(len(agy_calls.read_text().splitlines()), 1)
                self.assertIn("gemini-4-neon-xhigh", agy_calls.read_text())

                # Verify readiness.local.json now records chatgpt-primary blocked until 1500
                readiness_data = json.loads(rpath.read_text(encoding="utf-8"))
                self.assertEqual(readiness_data["quota_groups"]["chatgpt-primary"]["blocked_until"], 1500)

                # Task 2 at now=1200: model-selector skips chatgpt-primary entirely on first try -> 0 new codex calls!
                c2, _ = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t2", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(sel_state),
                    "--decision-file", str(decision_path), "--dry-run", "--run-id", "run-t2",
                ], now_val=1200)
                self.assertEqual(c2, 11)
                c2_exec, r2_exec = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "approve", "--run-id", "run-t2", "--run-now",
                ], now_val=1200)
                self.assertEqual(c2_exec, 0, msg=r2_exec)
                self.assertEqual(len(codex_calls.read_text().splitlines()), 1)
                self.assertEqual(len(agy_calls.read_text().splitlines()), 2)
            finally:
                if old_codex is None:
                    os.environ.pop("OMB_CODEX_BIN", None)
                else:
                    os.environ["OMB_CODEX_BIN"] = old_codex
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_explicit_implementation_waits_without_inference_or_pin(self):
        self._check_initial_cooldown(implementation=True)

    def test_initial_planner_accepts_temporary_math_cooldown_without_running_worker(self):
        self._check_initial_cooldown(implementation=False)

    def _check_initial_cooldown(self, implementation):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            ready = _seed_readiness(root, ["codex-sol-62"])
            data = json.loads(ready.read_text())
            data["quota_groups"]["chatgpt-primary"] = {"blocked_until": 1500}
            ready.write_text(json.dumps(data))
            plan = root / "plan.json"
            plan.write_text(json.dumps({
                "schema_version": 1, "plan_id": "math-paused", "project_root": str(repo), "goal": "math",
                "tasks": [{"task_id": "t", "title": "Math", "goal": "Check PDE proof", "depends_on": [],
                           "acceptance": ["Proof checked"], "verification": ["true"], "write_paths": ["a.txt"],
                           "read_paths": [], "resources": [], "required_tools": ["repository", "shell"],
                           "environment": "local", "role": "worker", "routing_intent": "math",
                           "requested_profile": "codex-sol-62"}],
            }))
            options = []
            if implementation:
                data = json.loads(plan.read_text())
                task = data["tasks"][0]
                task.pop("requested_profile")
                task.update(routing_intent="implementation", goal="Implement parser")
                plan.write_text(json.dumps(data))
                catalog = root / "catalog.json"
                profiles = json.loads((MODEL_SELECTOR_ROOT / "config/catalog.local.json").read_text())["profiles"]
                profile = next(p for p in profiles if p["id"] == "codex-sol-62")
                catalog.write_text(json.dumps({"version": "test", "profiles": [profile], "infer_intent": False}))
                options = ["--catalog", str(catalog)]
            common = ["--state-dir", str(root / "state"), "--db", str(root / "runner.sqlite3")]
            code, result = self._run_cli([*common, "start", "--plan", str(plan), "--repo", str(repo),
                                          "--task-id", "t", "--readiness", str(ready),
                                          "--selector-state", str(root / "selector.sqlite3"), "--run-id", "initial", *options])
            self.assertEqual(code, 10, result)
            self.assertEqual(result["resume_after"], 1500)
            if implementation:
                return
            code, result = self._run_cli([*common, "resume", "--run-id", "initial"], now_val=1500)
            self.assertEqual(code, 11, result)
            self.assertEqual(result["state"], "PAUSED_APPROVAL")

    def test_exhausting_all_quotas_pauses_then_resume_due_completes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "pause-resume-plan",
                "project_root": str(repo),
                "goal": "Test PAUSED_QUOTA and resume --due",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Task 1",
                    "goal": "Update a.txt",
                    "depends_on": [],
                    "acceptance": ["a.txt updated"],
                    "verification": ["grep -q resumed a.txt"],
                    "write_paths": ["a.txt"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            flag_file = root / "quota_ok"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
_ = sys.stdin.read()
if not Path({str(flag_file)!r}).exists():
    sys.stderr.write("429 quota exceeded. Retry-After: 300\\n")
    sys.exit(1)
Path("a.txt").write_text("resumed\\n", encoding="utf-8")
print(json.dumps({{
    "conversation_id": "conv-resumed",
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
                sel_state = root / "selector.sqlite3"
                db_path = root / "runner.sqlite3"
                sdir = root / "rstate"

                c_pause, r_pause = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(sel_state),
                    "--authorize", "--run-id", "run-quota",
                ], now_val=1000)
                self.assertEqual(c_pause, 10, msg=r_pause)
                self.assertEqual(r_pause["state"], "PAUSED_QUOTA")
                self.assertEqual(r_pause["pause_reason"], "quota_exhausted")
                self.assertGreaterEqual(r_pause["resume_after"], 1300)

                # Before resume_after (now=1100): resume --due finds 0 due runs.
                _, r_not_due = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "resume", "--due",
                ], now_val=1100)
                self.assertEqual(r_not_due["resumed_count"], 0)

                # Past resume_after (now=1400): quota recovers -> resume --due drives to DONE!
                flag_file.write_text("ok\n", encoding="utf-8")
                c_res, r_res = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "resume", "--due",
                ], now_val=1400)
                self.assertEqual(c_res, 0)
                self.assertEqual(r_res["resumed_count"], 1)
                self.assertEqual(r_res["runs"][0]["state"], "DONE")
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_codex_subscription_429_falls_back_to_opencode_openai_api(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["codex-sol-62", "opencode-openai-sol"], now=1000)

            decision_path = root / "decision.json"
            decision_path.write_text(json.dumps({
                "answers": {
                    "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
                    "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                    "complexity": {"type": "score", "score": 3.0, "probabilities": {"0": 0.0, "1": 0.0, "2": 0.0, "3": 1.0}, "confidence": 0.95},
                    "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.0}, "confidence": 0.95},
                }
            }), encoding="utf-8")

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "opencode-openai-fallback-plan",
                "project_root": str(repo),
                "goal": "Fallback from chatgpt-primary to opencode openai-api on 429",
                "tasks": [
                    {
                        "task_id": "t1",
                        "title": "Task 1",
                        "goal": "Update a.txt",
                        "depends_on": [],
                        "acceptance": ["a.txt updated"],
                        "verification": ["grep -q from-opencode-api a.txt"],
                        "write_paths": ["a.txt"],
                        "read_paths": [],
                        "resources": [],
                        "required_tools": ["repository", "shell"],
                        "environment": "local",
                        "preference": "quality",
                        "role": "worker",
                    },
                ],
            }), encoding="utf-8")

            codex_calls = root / "codex_calls.txt"
            opencode_models = root / "opencode_models.txt"
            mock_codex = _write_exec(
                root / "mock-codex",
                f"""
import sys
with open({str(codex_calls)!r}, "a") as f:
    f.write("called\\n")
sys.stderr.write("429 usage limit reached. Retry-After: 600\\n")
sys.exit(1)
""",
            )
            mock_opencode = _write_exec(
                root / "mock-opencode",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
model = args[args.index("--model") + 1]
with open({str(opencode_models)!r}, "a") as f:
    f.write(model + "\\n")
Path("a.txt").write_text("from-opencode-api\\n", encoding="utf-8")
payload = {{
    "status": "completed",
    "changed_files": ["a.txt"],
    "commit_sha": None,
    "test_summary": "ok",
    "remaining_issues": [],
    "question": None,
}}
print(json.dumps({{"type": "step_start", "sessionID": "ses-openai-api"}}))
print(json.dumps({{"type": "text", "sessionID": "ses-openai-api", "part": {{"messageID": "m1", "text": json.dumps(payload)}}}}))
print(json.dumps({{"type": "step_finish", "sessionID": "ses-openai-api", "part": {{"messageID": "m1", "reason": "stop"}}}}))
""",
            )

            env_keys = ("OMB_CODEX_BIN", "OMB_OPENCODE_BIN")
            prev = {k: os.environ.get(k) for k in env_keys}
            os.environ["OMB_CODEX_BIN"] = mock_codex
            os.environ["OMB_OPENCODE_BIN"] = mock_opencode
            try:
                sel_state = root / "selector.sqlite3"
                db_path = root / "runner.sqlite3"
                sdir = root / "rstate"
                c_dry, r_dry = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(sel_state),
                    "--decision-file", str(decision_path),
                    "--dry-run", "--run-id", "run-opencode-api-fb",
                ], now_val=1000)
                self.assertEqual(c_dry, 11, msg=r_dry)
                code, out = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "approve", "--run-id", "run-opencode-api-fb", "--run-now",
                ], now_val=1000)
                self.assertEqual(code, 0, msg=out)
                self.assertEqual(out["state"], "DONE")
                self.assertEqual(codex_calls.read_text().splitlines(), ["called"])
                self.assertEqual(opencode_models.read_text().splitlines(), ["openai/gpt-6.2-sol"])
                readiness = json.loads(rpath.read_text(encoding="utf-8"))
                self.assertGreater(readiness["quota_groups"]["chatgpt-primary"]["blocked_until"], 1000)
                self.assertNotIn("openai-api", readiness["quota_groups"])
            finally:
                for k, v in prev.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
