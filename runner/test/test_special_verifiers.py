from contextlib import closing, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import sys
import unittest

from omb_runner import state_machine as sm
from omb_runner import store
from omb_runner.cli import main as runner_main
from omb_runner.config import RunnerConfig

MODEL_SELECTOR_ROOT = Path(os.environ.get("AGENT_MACHINERY_ROOT") or Path(__file__).resolve().parents[2]) / "model-selector"
EGM_PLUGIN_ROOT = RunnerConfig.from_env().egm_plugin_root


def _write_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable} -B\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "guide.md").write_text(
        "# Guide\n\nSee [Architecture](arch.md) and [External](https://example.com).\n",
        encoding="utf-8",
    )
    (repo / "docs" / "arch.md").write_text("# Architecture\n\nUses src/app.py.\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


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


def _acceptance_contract_sha256(plan: dict, case: dict) -> str:
    contract = {key: plan.get(key) for key in ("project_id", "plan_id", "task_id", "revision", "artifact_id", "target_surface")}
    contract["case"] = {
        key: case.get(key)
        for key in ("id", "task_ref", "feature_id", "role", "owner", "mode", "steps", "expected", "preconditions")
    }
    contract["case"]["required"] = case.get("required", True)
    return hashlib.sha256(
        json.dumps(contract, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    ).hexdigest()


class SpecialVerifiersTests(unittest.TestCase):
    def _run_cli(self, argv, *, now_val=1000):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_main(argv, now_fn=lambda: now_val)
        return code, json.loads(buf.getvalue())

    def test_code_review_deep_finders_and_synthesizer_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "deep-review-ok",
                "project_root": str(repo),
                "goal": "Fix add and deep review",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add",
                    "depends_on": [],
                    "acceptance": ["add returns a+b"],
                    "verification": ["true"],
                    "write_paths": ["src/app.py"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            calls_log = root / "calls.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = ""
for a in args:
    if a.startswith("--print="):
        prompt = a[len("--print="):]
mode = args[args.index("--mode") + 1]
with open({str(calls_log)!r}, "a") as f:
    f.write(json.dumps({{"mode": mode, "has_conv": "--conversation" in args, "head": prompt[:140]}}) + "\\n")

if "종합기(Synthesizer)" in prompt:
    out = {{"role": "code-reviewer", "verdict": "pass", "findings": ["NIT: add docstring"], "checked_sha": None, "evidence": ["synth ok"], "unverified_items": ["external GUI/browser verification out of scope"], "next_action": None}}
elif "Finder 1" in prompt:
    out = {{"role": "finder1", "verdict": "pass", "findings": ["NIT: add docstring"], "checked_sha": None, "evidence": ["src/app.py"], "unverified_items": [], "next_action": None}}
elif "Finder 2" in prompt:
    out = {{"role": "finder2", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["src/app.py"], "unverified_items": [], "next_action": None}}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-d", "structured_output": out}}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-deep-code", "--authorize", "--run-id", "run-deep-1",
                ])
                self.assertEqual(code, 0, msg=res)
                self.assertEqual(res["state"], "DONE")
                self.assertEqual(res["verification_results"]["code-reviewer"]["role"], "code-reviewer")
                self.assertEqual(res["gate_summary"]["advisory_unverified"], {
                    "code-reviewer": ["external GUI/browser verification out of scope"],
                })

                report_path = sdir / "runs" / "run-deep-1" / "reports" / "code-review-deep.md"
                self.assertTrue(report_path.is_file())
                rep_text = report_path.read_text(encoding="utf-8")
                self.assertIn("review_status=complete", rep_text)
                self.assertIn("finder1=completed", rep_text)
                self.assertIn("finder2=completed", rep_text)

                calls = [json.loads(l) for l in calls_log.read_text().splitlines()]
                # 1 worker + 2 finders + 1 synthesizer = 4 calls; all 3 review calls fresh & plan mode
                self.assertEqual(len(calls), 4)
                for c in calls[1:]:
                    self.assertEqual(c["mode"], "plan")
                    self.assertFalse(c["has_conv"])
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_code_review_deep_finder_failure_marks_incomplete_never_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "deep-review-inc",
                "project_root": str(repo),
                "goal": "Fail finder2",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add",
                    "depends_on": [],
                    "acceptance": ["ok"],
                    "verification": ["true"],
                    "write_paths": ["src/app.py"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            mock_agy = _write_exec(
                root / "mock-agy",
                """
import json, sys
from pathlib import Path
prompt = ""
for a in sys.argv[1:]:
    if a.startswith("--print="):
        prompt = a[len("--print="):]
if "Finder 1" in prompt:
    out = {"role": "finder1", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": [], "next_action": None}
elif "Finder 2" in prompt:
    sys.stderr.write("finder2 crashed\\n")
    sys.exit(1)
elif "종합기(Synthesizer)" in prompt:
    raise AssertionError("Synthesizer must NOT run when a finder failed")
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}
print(json.dumps({"conversation_id": "c", "structured_output": out}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-deep-code", "--authorize", "--max-retries", "0", "--run-id", "run-deep-inc",
                ])
                self.assertEqual(code, 1, msg=res)
                self.assertEqual(res["state"], "BLOCKED")
                self.assertEqual(res["verification_results"]["code-reviewer"]["verdict"], "unverified")
                rep_text = (sdir / "runs" / "run-deep-inc" / "reports" / "code-review-deep.md").read_text()
                self.assertIn("review_status=incomplete", rep_text)
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_code_review_deep_429_preserves_completed_finder_across_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            # Both profiles available; quality picks codex-sol-62 first, fallback is agy-neon-high
            rpath = _seed_readiness(root, ["codex-sol-62", "agy-neon-high"], now=1000)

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
                "plan_id": "deep-429",
                "project_root": str(repo),
                "goal": "Test finder partial 429 fallback",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Fix add",
                    "goal": "Fix add",
                    "depends_on": [],
                    "acceptance": ["ok"],
                    "verification": ["true"],
                    "write_paths": ["src/app.py"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "preference": "quality",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            agy_calls = root / "agy_calls.jsonl"
            mock_codex = _write_exec(
                root / "mock-codex",
                """
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = sys.stdin.read()
out_path = Path(args[args.index("-o") + 1])
if "Synthesizer" in prompt.splitlines()[0]:
    out_path.write_text(json.dumps({"role": "code-reviewer", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": [], "next_action": None}))
elif "Finder 2" in prompt.splitlines()[0]:
    out_path.write_text(json.dumps({"role": "finder2", "verdict": "pass", "findings": ["NIT: minor"], "checked_sha": None, "evidence": ["ok"], "unverified_items": [], "next_action": None}))
elif "Finder 1" in prompt:
    out_path.write_text(json.dumps({"role": "finder1", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": [], "next_action": None}))
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out_path.write_text(json.dumps({"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}))
print(json.dumps({"type": "thread.started", "thread_id": "thr-c"}))
""",
            )
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
prompt = ""
for a in sys.argv[1:]:
    if a.startswith("--print="):
        prompt = a[len("--print="):]
with open({str(agy_calls)!r}, "a") as f:
    first_line = prompt.splitlines()[0] if prompt else ""
    f.write(first_line + "\\n")
first_line = prompt.splitlines()[0] if prompt else ""
if "독립 코드 리뷰어 Finder 1" in first_line:
    raise AssertionError("Finder 1 already completed on codex and must NOT re-run on fallback!")
elif "독립 코드 리뷰어 Finder 2" in first_line:
    sys.stderr.write("HTTP 429 rate limit exceeded. Retry-After: 400\\n")
    sys.exit(1)
else:
    raise AssertionError(f"Unexpected agy prompt header: {{first_line}}")
""",
            )
            old_codex = os.environ.get("OMB_CODEX_BIN")
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_CODEX_BIN"] = mock_codex
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                db_path = root / "runner.sqlite3"
                # Use --dry-run then approve so simulation decision is allowed for test
                c0, _ = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--decision-file", str(decision_path), "--verify-deep-code", "--dry-run", "--run-id", "run-d429",
                ], now_val=1000)
                self.assertEqual(c0, 11)
                c1, r1 = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "approve", "--run-id", "run-d429", "--run-now",
                ], now_val=1000)
                self.assertEqual(c1, 0, msg=r1)
                self.assertEqual(r1["state"], "DONE")
                with closing(store.connect(db_path)) as conn:
                    attempts = store.list_step_attempts(conn, "run-d429")
                actual = [(a["step_name"].split(":")[-1], a["executor"], a["status"])
                          for a in attempts if a["step_name"].startswith("verify:code-reviewer:")]
                self.assertCountEqual(actual, [("finder1", "codex", "ok"), ("finder2", "agy", "quota_429"),
                                               ("finder2", "codex", "ok"), ("synth", "codex", "ok")])
            finally:
                if old_codex is None:
                    os.environ.pop("OMB_CODEX_BIN", None)
                else:
                    os.environ["OMB_CODEX_BIN"] = old_codex
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_egm_docs_comprehension_isolation_and_retry_once_not_run(self):
        if not EGM_PLUGIN_ROOT.is_dir():
            self.skipTest("EGM plugin not present")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "egm-docs-test",
                "project_root": str(repo),
                "goal": "SECRET_GOAL_MUST_NOT_LEAK_TO_COMPREHENSION",
                "tasks": [{
                    "task_id": "t1",
                    "title": "Update guide",
                    "goal": "SECRET_TASK_GOAL_FOR_WORKER_ONLY",
                    "depends_on": [],
                    "acceptance": ["guide updated"],
                    "verification": ["true"],
                    "write_paths": ["docs/guide.md"],
                    "read_paths": ["src/app.py"],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            prompts_log = root / "egm_prompts.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
prompt = ""
for a in sys.argv[1:]:
    if a.startswith("--print="):
        prompt = a[len("--print="):]
with open({str(prompts_log)!r}, "a") as f:
    f.write(json.dumps({{"prompt": prompt}}) + "\\n")

if "Comprehension Goldfish" in prompt:
    out = {{
        "role": "comprehension",
        "verdict": "pass",
        "findings": [],
        "checked_sha": None,
        "evidence": ["What this proposes: guide links arch.md. How the existing system works, per this document: simple guide."],
        "unverified_items": [],
        "next_action": None,
    }}
elif "Codebase Details Goldfish" in prompt:
    out = {{"role": "codebase-details", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["checked arch.md"], "unverified_items": [], "next_action": None}}
elif "EGM Synthesizer Persona" in prompt:
    out = {{"role": "docs-auditor", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["synthesized"], "unverified_items": [], "next_action": None}}
else:
    Path("docs/guide.md").write_text("# Guide\\n\\nUpdated. See [Architecture](arch.md).\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["docs/guide.md"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-egm", "structured_output": out}}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                sdir = root / "rstate"
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-egm-docs", "docs/guide.md", "--egm-preset", "light",
                    "--authorize", "--run-id", "run-egm-ok",
                ])
                self.assertEqual(code, 0, msg=res)
                self.assertEqual(res["state"], "DONE")

                egm_dir = sdir / "runs" / "run-egm-ok" / "reports" / "egm"
                self.assertTrue((egm_dir / "comprehension_report.md").is_file())
                self.assertTrue((egm_dir / "goldfish_review_report.md").is_file())

                recorded = [json.loads(l)["prompt"] for l in prompts_log.read_text().splitlines()]
                comp_prompt = next(p for p in recorded if "Comprehension Goldfish" in p)
                code_prompt = next(p for p in recorded if "Codebase Details Goldfish" in p)
                self.assertNotIn("SECRET_TASK_GOAL_FOR_WORKER_ONLY", comp_prompt)
                self.assertNotIn("arch.md", comp_prompt)
                self.assertNotIn("GoldfishContext", comp_prompt)
                self.assertIn("arch.md", code_prompt)
                self.assertIn("src/app.py", code_prompt)
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

            # Now test retry-once then not_run -> verdict=unverified -> BLOCKED!
            fail_counts = root / "cd_fail_count.txt"
            mock_agy_fail = _write_exec(
                root / "mock-agy-fail",
                f"""
import json, sys
from pathlib import Path
prompt = ""
for a in sys.argv[1:]:
    if a.startswith("--print="):
        prompt = a[len("--print="):]
if "Comprehension Goldfish" in prompt:
    out = {{"role": "comprehension", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["paraphrase"], "unverified_items": [], "next_action": None}}
elif "Codebase Details Goldfish" in prompt:
    cf = Path({str(fail_counts)!r})
    n = int(cf.read_text()) + 1 if cf.exists() else 1
    cf.write_text(str(n))
    sys.stderr.write("crash\\n")
    sys.exit(1)
else:
    Path("docs/guide.md").write_text("# Guide\\n\\nUpdated 2. See [Architecture](arch.md).\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["docs/guide.md"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-f", "structured_output": out}}))
""",
            )
            os.environ["OMB_AGY_BIN"] = mock_agy_fail
            try:
                sdir2 = root / "rstate2"
                code2, res2 = self._run_cli([
                    "--db", str(root / "runner2.sqlite3"), "--state-dir", str(sdir2),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel2.sqlite3"),
                    "--verify-egm-docs", "docs/guide.md", "--egm-preset", "light",
                    "--authorize", "--max-retries", "0", "--run-id", "run-egm-notrun",
                ])
                self.assertEqual(code2, 1, msg=res2)
                self.assertEqual(res2["state"], "BLOCKED")
                self.assertEqual(int(fail_counts.read_text()), 2)  # initial + 1 retry
                self.assertEqual(res2["verification_results"]["docs-auditor"]["verdict"], "unverified")
                self.assertIn("egm:codebase-details:not_run", res2["verification_results"]["docs-auditor"]["unverified_items"])
                rep = (sdir2 / "runs" / "run-egm-notrun" / "reports" / "egm" / "goldfish_review_report.md").read_text()
                self.assertIn("| `codebase-details` | not run |", rep)
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_gui_external_pauses_then_approves_with_bound_acceptance_results(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            base_sha = _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "gui-ext-test",
                "project_root": str(repo),
                "goal": "GUI task with external Dogfood Eater handoff",
                "tasks": [{
                    "task_id": "t1",
                    "title": "GUI feature",
                    "goal": "Update app",
                    "depends_on": [],
                    "acceptance": ["GUI case passes"],
                    "verification": ["true"],
                    "write_paths": ["src/app.py"],
                    "read_paths": [],
                    "resources": [],
                    "required_tools": ["repository", "shell"],
                    "environment": "local",
                    "requested_profile": "agy-neon-high",
                    "role": "worker",
                }],
            }), encoding="utf-8")

            mock_agy = _write_exec(
                root / "mock-agy",
                """
import json, subprocess, sys
from pathlib import Path
_ = sys.stdin.read()
p = Path("src/app.py")
prev = p.read_text(encoding="utf-8") if p.exists() else ""
p.write_text("def add(a, b):\\n    return a + b\\n# rev " + str(len(prev)) + "\\n", encoding="utf-8")
subprocess.run(["git", "add", "src/app.py"], check=True)
subprocess.run(["git", "commit", "-q", "-m", "fix app"], check=True)
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
print(json.dumps({
    "conversation_id": "conv-gui",
    "structured_output": {
        "status": "completed",
        "changed_files": ["src/app.py"],
        "commit_sha": sha,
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
                sdir = root / "rstate"
                db_path = root / "runner.sqlite3"
                c_p, r_p = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-gui-external", "--authorize", "--run-id", "run-gui-1",
                ])
                self.assertEqual(c_p, 11, msg=r_p)
                self.assertEqual(r_p["state"], "PAUSED_APPROVAL")
                self.assertEqual(r_p["pause_reason"], "awaiting_external_gui_verification")

                handoff = json.loads((sdir / "runs" / "run-gui-1" / "reports" / "gui-handoff.json").read_text())
                cur_sha = handoff["current_sha"]
                self.assertNotEqual(cur_sha, base_sha)

                artifact_id = "sha256:" + ("a" * 64)
                case = {
                    "id": "btn-click",
                    "task_ref": "t1",
                    "feature_id": "f1",
                    "role": "native tester",
                    "owner": "Dogfood Eater",
                    "mode": "native_interaction",
                    "required": True,
                    "preconditions": ["app built"],
                    "steps": ["click button"],
                    "expected": ["value updated"],
                }
                acc_plan = {
                    "schema_version": 1,
                    "project_id": "gui-proj",
                    "plan_id": "acc-plan-1",
                    "task_id": "acc-task-1",
                    "stage": "bound",
                    "revision": cur_sha,
                    "artifact_id": artifact_id,
                    "target_surface": "native",
                    "features": [{"id": "f1", "required_modes": ["native_interaction"]}],
                    "cases": [case],
                }
                acc_plan_path = root / "acceptance-plan.json"
                acc_plan_path.write_text(json.dumps(acc_plan), encoding="utf-8")

                # 1. Mismatched revision fails -> FIX_LOOP / BLOCKED (with max_retries=0 on separate run, or test valid pass here)
                acc_results_ok = {
                    "schema_version": 1,
                    "project_id": "gui-proj",
                    "plan_id": "acc-plan-1",
                    "task_id": "acc-task-1",
                    "revision": cur_sha,
                    "artifact_id": artifact_id,
                    "cases": [{
                        "id": "btn-click",
                        "owner": "Dogfood Eater",
                        "mode": "native_interaction",
                        "revision": cur_sha,
                        "artifact_id": artifact_id,
                        "status": "passed",
                        "assignment_ref": "assign-1",
                        "result_ref": "res-1",
                        "observed_at": "2026-11-22T18:30:00+09:00",
                        "observed": "updated",
                        "evidence": ["screenshot.png"],
                        "contract_sha256": _acceptance_contract_sha256(acc_plan, case),
                    }],
                }
                acc_res_path = root / "acceptance-results.json"
                acc_res_path.write_text(json.dumps(acc_results_ok), encoding="utf-8")

                c_ok, r_ok = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "approve", "--run-id", "run-gui-1",
                    "--acceptance-plan", str(acc_plan_path),
                    "--acceptance-results", str(acc_res_path),
                    "--run-now",
                ])
                self.assertEqual(c_ok, 0, msg=r_ok)
                self.assertEqual(r_ok["state"], "DONE")
                self.assertEqual(r_ok["verification_results"]["dogfood-eater"]["verdict"], "pass")

                # 2. Verify mismatched revision in acceptance-results triggers failure (not infinite pause)
                c_p2, _ = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-gui-external", "--authorize", "--max-retries", "0", "--run-id", "run-gui-bad",
                ])
                self.assertEqual(c_p2, 11)
                bad_res = dict(acc_results_ok, revision="0" * 40)
                bad_res_path = root / "acceptance-results-bad.json"
                bad_res_path.write_text(json.dumps(bad_res), encoding="utf-8")
                c_bad, r_bad = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(sdir),
                    "approve", "--run-id", "run-gui-bad",
                    "--acceptance-plan", str(acc_plan_path),
                    "--acceptance-results", str(bad_res_path),
                    "--run-now",
                ])
                self.assertEqual(c_bad, 1, msg=r_bad)
                self.assertEqual(r_bad["state"], "BLOCKED")
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy

    def test_readonly_code_reviewer_prompts_forbid_sandbox_test_unverified(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            _init_git_repo(repo)
            rpath = _seed_readiness(root, ["agy-neon-high"], now=1000)

            plan_path = root / "plan.json"
            task = {
                "task_id": "t1",
                "title": "Fix add",
                "goal": "Fix add",
                "depends_on": [],
                "acceptance": ["add returns a+b"],
                "verification": ["true"],
                "write_paths": ["src/app.py"],
                "read_paths": [],
                "resources": [],
                "required_tools": ["repository", "shell"],
                "environment": "local",
                "requested_profile": "agy-neon-high",
                "role": "worker",
            }
            plan_path.write_text(json.dumps({
                "schema_version": 1,
                "plan_id": "deep-sandbox-rule",
                "project_root": str(repo),
                "goal": "Check read-only sandbox prompt",
                "tasks": [task],
            }), encoding="utf-8")

            prompts_log = root / "prompts.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
prompt = next((a[len("--print="):] for a in args if a.startswith("--print=")), "")
with open({str(prompts_log)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"prompt": prompt}}, ensure_ascii=False) + "\\n")
if "종합기(Synthesizer)" in prompt:
    out = {{"role": "code-reviewer", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": ["sandbox EPERM"], "next_action": None}}
elif "Finder 1" in prompt:
    out = {{"role": "finder1", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": ["sandbox EPERM"], "next_action": None}}
elif "Finder 2" in prompt:
    out = {{"role": "finder2", "verdict": "pass", "findings": [], "checked_sha": None, "evidence": ["ok"], "unverified_items": [], "next_action": None}}
else:
    Path("src/app.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    out = {{"status": "completed", "changed_files": ["src/app.py"], "commit_sha": None, "test_summary": "ok", "remaining_issues": [], "question": None}}
print(json.dumps({{"conversation_id": "conv-sb", "structured_output": out}}))
""",
            )
            old_agy = os.environ.get("OMB_AGY_BIN")
            os.environ["OMB_AGY_BIN"] = mock_agy
            try:
                code, res = self._run_cli([
                    "--db", str(root / "runner.sqlite3"), "--state-dir", str(root / "rstate"),
                    "start", "--plan", str(plan_path), "--task-id", "t1", "--repo", str(repo),
                    "--readiness", str(rpath), "--selector-state", str(root / "sel.sqlite3"),
                    "--verify-deep-code", "--authorize", "--run-id", "run-sb-1",
                ])
                self.assertEqual(code, 0, msg=res)
                self.assertEqual(res["state"], "DONE")
                recorded = [json.loads(l)["prompt"] for l in prompts_log.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(recorded), 4)
                for pr in recorded[1:]:
                    self.assertIn("읽기 전용 샌드박스", pr)
                    self.assertIn("unverified_items", pr)
                    self.assertIn("verdict", pr)

                ro_prompt = sm._build_verifier_prompt(
                    task,
                    {"role": "code-reviewer", "read_only": True, "resources": []},
                    worker_result={"status": "completed"},
                    current_sha="abc",
                )
                self.assertIn("읽기 전용 샌드박스", ro_prompt)
                rw_prompt = sm._build_verifier_prompt(
                    task,
                    {"role": "code-tester", "read_only": False, "resources": []},
                    worker_result={"status": "completed"},
                    current_sha="abc",
                )
                self.assertNotIn("읽기 전용 샌드박스 규칙", rw_prompt)
            finally:
                if old_agy is None:
                    os.environ.pop("OMB_AGY_BIN", None)
                else:
                    os.environ["OMB_AGY_BIN"] = old_agy


if __name__ == "__main__":
    unittest.main()
