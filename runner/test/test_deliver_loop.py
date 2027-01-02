"""End-to-end tests for `omb-runner deliver` merge-convergence loop."""
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from runner_test_case import _isolated_host_tuning

from omb_runner import deliver, evolution, merge_gui, state_machine, store
from omb_runner.cli import main as runner_main
from omb_runner.config import RunnerConfig


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        capture_output=True, text=True, env=env, check=True,
    ).stdout.strip()


def _write_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable} -B\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


MODEL_SELECTOR_ROOT = Path(__file__).resolve().parents[2] / "model-selector"


def _write_catalog(path: Path, *, codex_profile: str = "codex-sol-62") -> tuple[Path, Path]:
    cat_path = MODEL_SELECTOR_ROOT / "config" / "catalog.local.json"
    readiness = path.parent / "readiness.json"
    subprocess.run(
        [
            sys.executable, "-B", "-m", "model_selector.cli",
            "update-readiness", "--readiness", str(readiness),
            "--event", "set-availability", "--profile", codex_profile,
            "--availability", "available", "--verified-by", "operator",
            "--now", "1000",
        ],
        cwd=MODEL_SELECTOR_ROOT,
        env={"PYTHONPATH": str(MODEL_SELECTOR_ROOT / "src"), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, check=True,
    )
    return cat_path, readiness


def fake_docker(tools):
    """Use the real checkout and Git with Docker's mount and environment mapped locally."""
    tools.mkdir(parents=True, exist_ok=True)
    _write_exec(tools / "docker", """
import os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["rm", "-f"]:
    sys.exit(0)
assert args[0] == "run" and args[args.index("--network") + 1] == "none"
assert "--pull=never" in args
assert "--read-only" in args and args[args.index("--cap-drop") + 1] == "ALL"
assert args[args.index("--security-opt") + 1] == "no-new-privileges"
mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "--mount"]
source, = mounts
assert source.startswith("type=bind,src=") and source.endswith(",dst=/candidate,readonly")
checkout = Path(source.split(",")[1].removeprefix("src="))
assert Path.cwd() == checkout.parent
assert (checkout / ".git").is_dir() and not (checkout / ".git/objects/info/alternates").exists()
assert "[remote" not in (checkout / ".git/config").read_text()
assert "omb-runner-deliver-prepush:20261201" in args
env = {"PATH": os.environ["PATH"], "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_CONFIG_GLOBAL": os.devnull}
env.update(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "-e")
assert env["GIT_CONFIG_COUNT"] == "1" and env["GIT_CONFIG_KEY_0"] == "safe.directory"
assert env["GIT_CONFIG_VALUE_0"] == "/candidate"
env["GIT_CONFIG_VALUE_0"] = str(checkout)
sys.exit(subprocess.run(["/bin/sh", "-c", args[-1]], cwd=checkout, env=env).returncode)
""")
    return patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"})


class FakeGitHubFixture:
    """Local bare remote + working repo simulating GitHub's PR merge ref & status API."""

    def __init__(self, root: Path, *, pr: int = 14, profile_extra: dict | None = None):
        self.root = root
        self.pr = pr
        self.owner = "owner"
        self.repository = "owner/demo"
        self.bare = root / "origin.git"
        self.bare.mkdir()
        _git(self.bare, "init", "--bare", "-q")

        self.seed = root / "seed"
        self.seed.mkdir()
        _git(self.seed, "init", "-q", "-b", "main")
        _git(self.seed, "config", "user.name", "Owner")
        _git(self.seed, "config", "user.email", "owner@example.test")

        profile = {
            "branch_base_ref": "origin/main",
            "require_branch_review_on_push": False,
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "codex-sol-62",
                "stages": {
                    "slice": {"test_commands": ["python3 -B -m unittest -v test_app.py"]},
                    "pr": {"test_commands": ["python3 -B -m unittest -v test_app.py"]},
                    "merge": {"test_commands": ["python3 -B -m unittest -v test_app.py"]},
                },
            },
        }
        if profile_extra:
            profile.update(profile_extra)
        (self.seed / ".omb-runner.json").write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
        (self.seed / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
        (self.seed / "test_app.py").write_text(
            "import unittest\nfrom app import value\n\nclass AppTests(unittest.TestCase):\n"
            "    def test_value(self):\n        self.assertGreaterEqual(value(), 1)\n",
            encoding="utf-8",
        )
        _git(self.seed, "add", ".")
        _git(self.seed, "commit", "-q", "-m", "initial main")
        _git(self.seed, "remote", "add", "origin", str(self.bare))
        _git(self.seed, "push", "-q", "origin", "main:refs/heads/main")

        _git(self.seed, "checkout", "-q", "-b", "feature/pr14")
        (self.seed / "app.py").write_text("def value():\n    return 2\n", encoding="utf-8")
        _git(self.seed, "add", "app.py")
        _git(self.seed, "commit", "-q", "-m", "pr change")
        _git(self.seed, "push", "-q", "origin", "feature/pr14:refs/heads/feature/pr14")

        self.statuses: list[dict] = []
        self.merged_calls: list[dict] = []
        self._merge_scratch = root / "gh-merge-scratch"
        self._merge_cache: dict[tuple[str, str], str] = {}

    def advance_main(self, filename: str = "notes.txt", content: str = "main advanced\n") -> str:
        _git(self.seed, "checkout", "-q", "main")
        (self.seed / filename).write_text(content, encoding="utf-8")
        _git(self.seed, "add", filename)
        _git(self.seed, "commit", "-q", "-m", f"advance main: {filename}")
        _git(self.seed, "push", "-q", "origin", "main:refs/heads/main")
        return _git(self.bare, "rev-parse", "refs/heads/main")

    def head_sha(self) -> str:
        return _git(self.bare, "rev-parse", "refs/heads/feature/pr14")

    def base_sha(self) -> str:
        return _git(self.bare, "rev-parse", "refs/heads/main")

    def _compute_merge_sha(self) -> str:
        base = self.base_sha()
        head = self.head_sha()
        cached = self._merge_cache.get((base, head))
        if cached:
            _git(self.bare, "update-ref", f"refs/pull/{self.pr}/merge", cached)
            return cached
        if self._merge_scratch.exists():
            _git(self.bare, "worktree", "remove", "--force", str(self._merge_scratch))
        _git(self.bare, "worktree", "add", "--quiet", "--force", "--detach", str(self._merge_scratch), base)
        _git(self._merge_scratch, "config", "user.name", "GitHub")
        _git(self._merge_scratch, "config", "user.email", "noreply@github.com")
        _git(self._merge_scratch, "merge", "--quiet", "--no-ff", "-m", "synthetic PR merge", head)
        merge_sha = _git(self._merge_scratch, "rev-parse", "HEAD")
        _git(self.bare, "update-ref", f"refs/pull/{self.pr}/merge", merge_sha)
        _git(self.bare, "worktree", "remove", "--force", str(self._merge_scratch))
        self._merge_cache[(base, head)] = merge_sha
        return merge_sha

    def fake_github_api(self, endpoint: str, *args: str, timeout: int = 30):
        if endpoint == f"repos/{self.repository}":
            return {"id": 777, "full_name": self.repository}
        if endpoint == "user":
            return {"login": self.owner}
        if endpoint == f"repos/{self.repository}/git/ref/heads/main":
            return {"object": {"sha": self.base_sha()}}
        if endpoint == f"repos/{self.repository}/pulls/{self.pr}":
            base = self.base_sha()
            head = self.head_sha()
            merge = self._compute_merge_sha()
            return {
                "state": "open",
                "draft": False,
                "title": "Fix value helper",
                "user": {"login": self.owner},
                "base": {"ref": "main", "sha": base, "repo": {"full_name": self.repository}},
                "head": {"ref": "feature/pr14", "sha": head, "repo": {"full_name": self.repository}},
                "merge_commit_sha": merge,
            }
        if endpoint.startswith(f"repos/{self.repository}/statuses/"):
            sha = endpoint.rsplit("/", 1)[-1]
            parsed = {}
            for i, arg in enumerate(args):
                if arg == "-f" and i + 1 < len(args) and "=" in args[i + 1]:
                    k, v = args[i + 1].split("=", 1)
                    parsed[k] = v
            rec = {"sha": sha, "id": len(self.statuses) + 1, **parsed}
            self.statuses.append(rec)
            return dict(rec)
        if endpoint.startswith(f"repos/{self.repository}/commits/") and endpoint.endswith("/statuses?per_page=100"):
            sha = endpoint.split("/")[-2]
            return [s for s in reversed(self.statuses) if s["sha"] == sha]
        if endpoint == f"repos/{self.repository}/pulls/{self.pr}/merge":
            self.merged_calls.append(args)
        raise AssertionError(f"unexpected github_api endpoint: {endpoint}")



def _mock_codex_script(mode_file: Path, env_dump: Path) -> str:
    return f"""
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
prompt = sys.stdin.read()
out_path = None
for idx, a in enumerate(args):
    if a == "-o" and idx + 1 < len(args):
        out_path = Path(args[idx + 1])

# Record env visibility for credential-masking assertions
env_log = Path({str(env_dump)!r})
records = json.loads(env_log.read_text()) if env_log.exists() else []
records.append({{
    "GH_TOKEN": os.environ.get("GH_TOKEN"),
    "GITHUB_TOKEN": os.environ.get("GITHUB_TOKEN"),
    "GH_CONFIG_DIR": os.environ.get("GH_CONFIG_DIR"),
    "is_verifier": "Finder" in prompt or "Synthesizer" in prompt or "종합기" in prompt,
}})
env_log.write_text(json.dumps(records))

state_file = Path({str(mode_file)!r})
cfg = json.loads(state_file.read_text())
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()

is_finder = "Finder 1" in prompt or "Finder 2" in prompt
is_synth = "Synthesizer" in prompt or "종합기" in prompt

if is_finder or is_synth:
    if cfg.get("quota_once") and not cfg.get("quota_fired"):
        cfg["quota_fired"] = True
        state_file.write_text(json.dumps(cfg))
        print("HTTP 429 rate limit exceeded, retry after 5s", file=sys.stderr)
        sys.exit(1)
    app_text = Path("app.py").read_text(encoding="utf-8")
    payload = {{
        "role": "code-reviewer", "verdict": "pass", "findings": [],
        "checked_sha": sha,
        "evidence": [
            "app.py: inspected the return expression in value()",
            "test_app.py: checked assertions on the return value",
            ".omb-runner.json: compared candidate verification policy",
        ],
        "unverified_items": [], "next_action": None,
    }}
    if Path(".gitignore").is_file():
        payload["evidence"].append(".gitignore: checked build output exclusions")
    if cfg.get("contradictory_review"):
        payload["findings"] = ["1. SHOULD-FIX [return-value]: app.py:2 incorrect value"]
    elif cfg.get("fail_until_fixed") and "return 42" not in app_text:
        payload.update(
            verdict="fail", next_action="return 42 in app.py",
            findings=["BLOCKER [schema-contract-mismatch]: app.py:2 value() must return 42"],
        )
        if cfg.get("partial_review"):
            payload["findings"] = ["BLOCKER: app.py:2 | value() returns the wrong constant"]
            if "Finder 1" in prompt and not is_synth:
                payload["unverified_items"] = ["integration suite requires a writable temp directory"]
            if is_synth:
                payload["findings"].append("SHOULD_FIX: app.py:1 | additional uncorroborated issue")
else:
    # Worker executing in branch-rw
    if cfg.get("touch_control_plane"):
        p = Path(".omb-runner.json")
        data = json.loads(p.read_text(encoding="utf-8"))
        data["require_branch_review_on_push"] = False
        data["comment"] = "edited"
        p.write_text(json.dumps(data, indent=2) + "\\n", encoding="utf-8")
        changed = [".omb-runner.json", "app.py"]
    else:
        changed = ["app.py"]
    Path("app.py").write_text("def value():\\n    return 42\\n", encoding="utf-8")
    subprocess.run(["git", "add", *changed], check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fix value to 42"], check=True)
    new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    payload = {{
        "status": "completed",
        "changed_files": changed,
        "commit_sha": new_sha,
        "test_summary": "unittest ok",
        "remaining_issues": [],
        "question": None,
    }}

out_path.write_text(json.dumps(payload), encoding="utf-8")
print(json.dumps({{"type": "thread.started", "thread_id": "thr-deliver-test"}}))
"""


class DeliverLoopTests(unittest.TestCase):
    def setUp(self):
        # Several delivery suites also call this fixture's setUp directly.
        self.enterContext(_isolated_host_tuning())
        # Exercise the real target checks with GitHub URLs. Keep all git transport local.
        self.enterContext(patch.dict(os.environ, {"OMB_MAX_PARALLEL_VERIFIERS": "1"}))
        self.enterContext(fake_docker(Path(self.enterContext(tempfile.TemporaryDirectory()))))
        self.owner_dir = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ownership"
        self.enterContext(patch("omb_runner.pr_ownership.root", return_value=self.owner_dir))
        self.enterContext(patch.dict(os.environ, OMB_VM_CAPACITY="0"))
        self.origins = {}
        def local_transport(repo, *args, hooks_path=os.devnull, **kwargs):
            translated = [self.origins.get(arg, arg) for arg in args]
            if any("://" in arg or arg.startswith("git@") for arg in translated):
                raise AssertionError("unexpected remote transport")
            return deliver.clean_git(repo, "-c", f"core.hooksPath={hooks_path}", *translated, **kwargs)
        self.transport = self.enterContext(patch.object(deliver, "authenticated_git", side_effect=local_transport))

    def _run_cli(self, argv: list[str], *, now_val: int = 1000) -> tuple[int, dict]:
        argv = list(argv)
        if "--origin-url" in argv:
            idx = argv.index("--origin-url") + 1
            target = "https://github.com/owner/demo.git"
            self.origins[target] = argv[idx]
            argv[idx] = target
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_main(argv, now_fn=lambda: now_val)
        return code, json.loads(buf.getvalue())

    def _fixture(self, *, profile=None, **mode):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        gh = FakeGitHubFixture(root, profile_extra=profile)
        cat, ready = _write_catalog(root / "catalog.json")
        state = root / "state"
        self.db = state / "runner.sqlite3"
        self.calls = root / "calls.json"
        modes = root / "mode.json"
        modes.write_text(json.dumps(mode))
        cli = _write_exec(root / "codex", _mock_codex_script(modes, self.calls))
        self.enterContext(patch.dict(os.environ, {"OMB_CODEX_BIN": cli}))
        self.api = self.enterContext(patch.object(deliver, "github_api", side_effect=gh.fake_github_api))
        self.opts = ["--state-dir", str(state), "--db", str(self.db)]
        self.args = [*self.opts, "deliver", "--pr", "14", "--github-repo", gh.repository,
                     "--origin-url", str(gh.bare), "--catalog", str(cat), "--readiness", str(ready)]
        return gh

    def _approve(self, out):
        return self._run_cli([*self.opts, "approve", "--run-id", out["run_id"], "--run-now"])

    def test_deliver_validates_and_links_registered_work_item(self):
        gh = self._fixture()
        args = [*self.args, "--work-item-id", "W1"]
        code, out = self._run_cli(args)
        self.assertEqual(code, 2, out)
        self.assertIn("unknown work_item_id", out["error"])
        code, item = self._run_cli([*self.opts, "work-item", "register", "--id", "W1",
            "--project", "demo", "--title", "Deliver", "--acceptance", "Reviewed",
            "--candidate-sha", gh.head_sha(), "--require-role", "code-reviewer"])
        self.assertEqual(code, 0, item)
        code, out = self._run_cli(args)
        self.assertEqual(out["state"], "PAUSED_APPROVAL", out)
        _, status = self._run_cli([*self.opts, "work-item", "status", "--id", "W1"])
        self.assertEqual(status["runs"][0]["run_id"], out["run_id"])

    def test_repair_rejects_remote_rollback_after_api_snapshot(self):
        gh = self._fixture()
        expected_head, base = gh.head_sha(), gh.base_sha()
        worktree = deliver.ensure_branch_worktree(self.db.parent, "repair", gh.bare, expected_head)
        _git(worktree, "commit", "--allow-empty", "-qm", "repair")
        commit = _git(worktree, "rev-parse", "HEAD")
        transport = self.transport.side_effect

        def rollback(repo, *args, **kwargs):
            if args[0] == "push":
                _git(gh.bare, "update-ref", "refs/heads/feature/pr14", base)
                self.assertFalse(any(a.startswith(("--force", "+")) for a in args))
            return transport(repo, *args, **kwargs)

        self.transport.side_effect = rollback
        with self.assertRaisesRegex(deliver.DeliverError, "Unexpected negotiated PR ref or SHA"):
            deliver._push_commit_to_pr_branch(gh.bare, worktree, str(gh.bare), commit, "feature/pr14",
                repository=gh.repository, pr=14, base_ref="main", expected_base=base, expected_head=expected_head)
        self.assertEqual(gh.head_sha(), base)

    def test_deliver_gui_uses_independent_evidence_without_local_build(self):
        gui_specs = [
            dict(role="local-build", strategy="gui-background", required=False,
                 profile="codex-sol-62", build_cmd="exit 1"),
            dict(role="dogfood-eater", strategy="gui-external", acceptance_plan_path="plan.json"),
        ]
        gh = self._fixture(profile={"verification_policy": {
            "version": 1, "merge_review_profile": "codex-sol-62",
            "stages": {"slice": {}, "pr": {}, "merge": {"test_commands": ["true"], "verifiers": gui_specs}},
        }})

        def evidence(conn, config, repo, identity, profile, specs, **kwargs):
            return {"dogfood-eater": dict(verdict="pass", checked_sha=identity["candidate_sha"],
                                         evidence=[os.fsdecode(b"results-\xff.json")], unverified_items=[])}

        with (patch.object(merge_gui, "check", side_effect=evidence),
              patch("omb_runner.verifiers._run_gui_verify") as local_gui):
            code, out = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual((code, out.get("state")), (0, "DONE"), out)
        local_gui.assert_not_called()
        self.assertEqual(out["verification_results"]["local-build"]["unverified_items"], ["local-build"])
        self.assertTrue(gh.statuses)

    def test_preview_and_unauthorized_no_fix_never_dispatch_or_push(self):
        gh = self._fixture()
        before = gh.head_sha()
        code, preview = self._run_cli([*self.args, "--preview-policy"])
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["head_sha"], before)
        code, paused = self._run_cli([*self.args, "--no-fix", "--max-base-resyncs", "0"])
        self.assertEqual(code, 11, paused)
        self.assertFalse(paused["authorized"])
        duplicate, error = self._run_cli([*self.args, "--authorize"])
        self.assertEqual(duplicate, 2)
        self.assertIn("delivery_already_pending:" + paused["run_id"], error["error"])
        gh.advance_main()
        code, out = self._approve(paused)
        self.assertEqual(code, 1, out)
        self.assertIn("changed since authorization", out["deliver_error"])
        code, out = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual(code, 1, out)
        self.assertEqual(gh.head_sha(), before)
        self.assertFalse(self.calls.exists())
        self.assertFalse(gh.statuses or gh.merged_calls)

    def test_missing_required_log_cannot_publish_success_or_dispatch_review(self):
        gh = self._fixture()
        before = gh.head_sha()
        with patch("omb_runner.integrations.test_log", return_value=(0, None, "{")) as check:
            code, out = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual(code, 1, out)
        check.assert_called_once()
        self.assertIn("unittest_log_unverified", [f.get("reason") for f in out["gate_summary"]["failures"]])
        self.assertFalse(self.calls.exists())
        self.assertEqual(gh.head_sha(), before)
        self.assertEqual([r["state"] for r in gh.statuses], ["failure"])
        self.assertFalse(gh.merged_calls)

    def test_unsuccessful_merge_preflight_spends_no_review_credit(self):
        gh = self._fixture()
        (gh.seed / "app.py").write_text("def value():\n    return -1\n")
        _git(gh.seed, "commit", "-qam", "break required test")
        _git(gh.seed, "push", "-q", "origin", "HEAD:feature/pr14")
        before = gh.head_sha()
        code, out = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual(code, 1, out)
        self.assertFalse(out["gate_summary"]["passed"])
        self.assertTrue(any(f.get("reason") == "verification_command_failed" for f in out["gate_summary"]["failures"]))
        self.assertFalse(self.calls.exists())
        self.assertEqual(gh.head_sha(), before)
        self.assertEqual([r["state"] for r in gh.statuses], ["failure"])
        self.assertFalse(gh.merged_calls)

    def test_merge_preflight_and_invariant_run_git_in_isolated_checkout(self):
        command = 'test "$GIT_TEST_ASSUME_DIFFERENT_OWNER" = 1 && git diff --check "$OMB_DIFF_BASE"'
        gh = self._fixture()
        gh.advance_main(".omb-runner.json", json.dumps({
            "verification_policy": {"version": 1, "merge_review_profile": "codex-sol-62",
                                    "stages": {"slice": {}, "pr": {}, "merge": {"test_commands": [command]}}},
            "invariant_rules": [dict(name="isolated", scope="gating", when_paths=["app.py"],
                                     commands=[command], enforcement="block")],
        }))
        code, out = self._run_cli([*self.args, "--authorize"])
        self.assertEqual((code, out.get("state")), (0, "DONE"), out)
        preflight = out["gate_summary"]["checks"]
        self.assertEqual(preflight["repo_invariants"][0]["exit_code"], 0)

    def test_pinned_preflight_uses_one_container_and_keeps_its_payload(self):
        profile = Path(__file__).resolve().parents[2] / ".omb-runner.json"
        command, = json.loads(profile.read_text())["verification_policy"]["stages"]["merge"]["test_commands"]
        with tempfile.TemporaryDirectory() as root, patch.object(
            deliver.integrations, "run_verification_command", return_value=(0, False),
        ) as execute:
            deliver.run_candidate_test(command, repo_root=root, log_path=Path(root) / "log", timeout_sec=10)
        argv = shlex.split(execute.call_args.args[0])
        self.assertIn(deliver._MERGE_IMAGE, argv)
        self.assertNotIn(deliver._PREPUSH_IMAGE, argv)
        self.assertEqual(argv[-1], shlex.split(command)[-1])
        self.assertEqual(argv[argv.index("-w") + 1], "/candidate/runner")

    def test_container_git_trusts_only_the_read_only_mount(self):
        gh = self._fixture()
        with (deliver.candidate_test_checkout(gh.seed, gh.head_sha()) as checkout,
              fake_docker(gh.root / "bin")):
            unrelated = checkout.parent / "other"
            unrelated.mkdir()
            _git(unrelated, "init", "-q")
            log = gh.root / "ownership.log"
            self.assertEqual(deliver.run_candidate_test(
                'git diff --check "$OMB_DIFF_BASE" && ! git -C ../other rev-parse --git-dir',
                repo_root=str(checkout), log_path=log, timeout_sec=10,
                env_overrides={"OMB_DIFF_BASE": gh.base_sha()},
            ), (0, False), log.read_text())
            self.assertIn("dubious ownership", log.read_text())

    def test_no_fix_negative_review_cannot_start_worker_or_merge(self):
        gh = self._fixture(fail_until_fixed=True)
        before = gh.head_sha()
        code, out = self._run_cli([*self.args, "--no-fix", "--authorize", "--auto-merge", "merge"])
        self.assertEqual(code, 1, out)
        self.assertEqual(out["retry_count"], 0)
        self.assertEqual(gh.head_sha(), before)
        self.assertEqual([c["is_verifier"] for c in json.loads(self.calls.read_text())], [True] * 3)
        self.assertEqual([r["state"] for r in gh.statuses], ["failure"])
        self.assertFalse(gh.merged_calls)

    def test_move_during_quota_pause_stops_before_retry_or_publication(self):
        gh = self._fixture(quota_once=True)
        code, paused = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual(code, 10, paused)
        calls = self.calls.read_bytes()
        _git(gh.seed, "commit", "-q", "--allow-empty", "-m", "new head")
        _git(gh.seed, "push", "-q", "origin", "HEAD:feature/pr14")
        code, out = self._run_cli([*self.opts, "resume", "--run-id", paused["run_id"]],
                                  now_val=paused["resume_after"] + 1)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.calls.read_bytes(), calls)
        self.assertFalse(gh.statuses or gh.merged_calls)
        with closing(store.connect(self.db)) as conn:
            self.assertEqual(store.list_transition_events(conn, out["run_id"])[-1]["reason"],
                             "pr_head_moved_during_verification")

    def test_base_move_between_batches_resyncs_without_spending_fix_retry(self):
        gh = self._fixture(quota_once=True)
        code, paused = self._run_cli([*self.args, "--authorize"])
        self.assertEqual((code, paused["state"]), (10, "PAUSED_QUOTA"), paused)
        base = gh.advance_main()
        code, out = self._run_cli([*self.opts, "resume", "--run-id", paused["run_id"]],
                                  now_val=paused["resume_after"] + 1)
        self.assertEqual((code, out["state"], out["retry_count"]), (0, "DONE", 0), out)
        self.assertEqual(out["merge_candidate"]["base_sha"], base)
        self.assertEqual([s["sha"] for s in gh.statuses], [out["merge_candidate"]["candidate_sha"]])

    def test_candidate_status_missing_after_post_blocks_without_head_fallback(self):
        gh = self._fixture()
        def unapplied(endpoint, *args, **kwargs):
            if endpoint.endswith("/statuses?per_page=100"):
                return []
            return gh.fake_github_api(endpoint, *args, **kwargs)
        self.api.side_effect = unapplied
        code, out = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual((code, out["state"]), (1, "BLOCKED"), out)
        self.assertIn("did not apply status", out["deliver_error"])
        self.assertEqual([s["sha"] for s in gh.statuses], [out["merge_candidate"]["candidate_sha"]])

    def test_additional_control_plane_paths_require_revision_bound_approval(self):
        gh = self._fixture()
        paths = ["common-tools/common_tools.py", "model-selector/src/model_selector/core.py",
                 "model-selector/config/catalog.local.json", "model-selector/src/model_selector/catalog_schema.py",
                 "runner/scripts/new-gate", "runner/src/omb_runner/adapters/__init__.py",
                 "runner/src/omb_runner/selector_transport.py", "runner/src/omb_runner/future/entry.py", *[
            f"runner/src/omb_runner/{name}.py" for name in (
                "cli_runner", "opencode_stream", "spec_successors", "adapters/codex",
                "config", "catalog_schema", "readiness_schema")
        ]]
        before = gh.head_sha()
        for rel in paths:
            path = gh.seed / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("updated\n")
        _git(gh.seed, "add", "--", *paths)
        _git(gh.seed, "commit", "-qm", "repair control plane")
        head = _git(gh.seed, "rev-parse", "HEAD")
        result = deliver.check_control_plane_changes(gh.seed, before, head, [], None)
        self.assertTrue(result["requires_approval"])
        self.assertEqual(result["paths"], sorted(paths))
        approval = {**result, "approved": True, "sha": before}
        self.assertTrue(deliver.check_control_plane_changes(gh.seed, before, head, [], approval)["requires_approval"])

    def test_contract_excerpts_read_the_base_tree_even_after_deletion_and_replacement(self):
        gh = self._fixture()
        repo = gh.seed
        profile = {"review_context_files": ["contract", "link"],
                   "review_spec_context_rules": [{"when_paths": ["app.py"], "spec_paths": ["specs/**/*.md"]}]}
        (repo / "contract").write_text("base design")
        (repo / "link").symlink_to("contract")
        (repo / "specs").mkdir()
        (repo / "specs/rule.md").write_text("base rule")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "base contract")
        base = _git(repo, "rev-parse", "HEAD")
        (repo / "contract").write_text("replacement")
        (repo / "specs/rule.md").unlink()
        (repo / "specs/new.md").write_text("proposed rule")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "change contracts")
        load = deliver.repo_profile.load_review_contract
        self.assertEqual(load(repo, profile, ["app.py"], base=base),
                         ("### contract\nbase design", "### specs/rule.md\nbase rule"))
        self.assertEqual(load(repo, profile, ["notes"], base=base)[1], "")
        self.assertIn("replacement", load(repo, profile, ["app.py"])[0])
        self.assertIn("specs/rule.md", deliver.changed_paths(repo, base, "HEAD"))

    def test_uncertain_post_reconciles_status_without_rerunning_verifiers_or_merging(self):
        gh = self._fixture()
        def disconnect(endpoint, *args, **kwargs):
            response = gh.fake_github_api(endpoint, *args, **kwargs)
            if "/statuses/" in endpoint and len(gh.statuses) == 1:
                raise deliver.GitHubTransportError("connection dropped after first POST")
            return response
        self.api.side_effect = disconnect
        code, paused = self._run_cli([*self.args, "--no-fix", "--max-base-resyncs", "0", "--authorize"])
        self.assertEqual(code, 11, paused)
        self.assertEqual(paused["pause_reason"], "publication_uncertain")
        self.assertEqual(len(gh.statuses), 1)
        calls = self.calls.read_bytes()
        code, out = self._approve(paused)
        self.assertEqual(code, 0, out)
        self.assertTrue(out["gate_summary"]["passed"])
        self.assertEqual(self.calls.read_bytes(), calls)
        self.assertEqual([r["sha"] for r in gh.statuses], [gh._compute_merge_sha()])
        self.assertFalse(out["deliver_publication"]["merged"] or gh.merged_calls)
        resume = [*self.opts, "resume", "--run-id", out["run_id"]]
        with closing(store.connect(self.db)) as conn:
            run = store.load_run(conn, out["run_id"])
        worktree = Path(run["repo_root"])
        objects = Path(run["context"]["deliver_objects_dir"])
        self.assertFalse(worktree.exists())
        self.assertEqual(self._run_cli(resume)[0], 0)
        self.assertFalse(worktree.exists())
        held = objects.rename(objects.with_suffix(".saved"))
        try:
            self.assertNotEqual(self._run_cli(resume)[0], 0)
            self.assertFalse(objects.exists())
            objects.symlink_to(held, target_is_directory=True)
            self.assertNotEqual(self._run_cli(resume)[0], 0)
        finally:
            if objects.is_symlink():
                objects.unlink()
            held.rename(objects)
        self.assertEqual(self._run_cli(resume)[0], 0)
        self.assertEqual(self.calls.read_bytes(), calls)
        self.assertEqual(len(gh.statuses), 1)

    def test_actionable_findings_override_pass_in_finders_and_synth(self):
        gh = self._fixture(contradictory_review=True)
        code, out = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual((code, out["state"]), (1, "BLOCKED"), out)
        self.assertFalse(out["gate_summary"]["passed"])
        self.assertEqual(state_machine._classify_fix_loop_failures(out["gate_summary"]["failures"]), "light")
        self.assertTrue(all(s["state"] == "failure" for s in gh.statuses))
        with closing(store.connect(self.db)) as conn:
            attempts = {a["step_name"].rsplit(":", 1)[-1]: a["result"]
                        for a in store.list_step_attempts(conn, out["run_id"])
                        if a["step_name"].startswith("verify:code-reviewer:")}
        self.assertEqual(attempts.keys(), {"finder1", "finder2", "synth"})
        for result in attempts.values():
            self.assertEqual(result["verdict"], "fail")
            self.assertEqual(evolution.extract_review_defects(result["findings"]), ["return-value"])

    def test_publication_rejects_persisted_pass_with_actionable_finding(self):
        gh = self._fixture()
        publish = deliver.publish_gate_result

        def previously_saved_report(config, state_dir, run, ctx, *, desired_state):
            for reports in (ctx["verification_results"], ctx["gate_summary"]["checks"]["verifying"]):
                reports["code-reviewer"]["findings"] = ["* BLOCKER [return-value]: app.py:2 incorrect value"]
            return publish(config, state_dir, run, ctx, desired_state=desired_state)

        with patch.object(deliver, "publish_gate_result", side_effect=previously_saved_report):
            code, out = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual((code, out["state"]), (1, "BLOCKED"), out)
        self.assertEqual(out["deliver_error"], "incomplete_deep_review_evidence")
        self.assertFalse(gh.statuses or gh.merged_calls)

    def test_changed_merge_ref_after_first_status_blocks_head_and_merge(self):
        gh = self._fixture()
        def moved(endpoint, *args, **kwargs):
            response = gh.fake_github_api(endpoint, *args, **kwargs)
            if gh.statuses and "/pulls/" in endpoint:
                response["merge_commit_sha"] = "a" * 40
            return response
        self.api.side_effect = moved
        code, out = self._run_cli([*self.args, "--no-fix", "--auto-merge", "squash", "--authorize"])
        self.assertEqual(code, 1, out)
        self.assertEqual([r["sha"] for r in gh.statuses], [out["merge_candidate"]["candidate_sha"]])
        self.assertFalse(gh.merged_calls)

    def test_resuming_publication_checks_immutable_snapshot_and_never_recreates_it(self):
        gh = self._fixture()
        def disconnect(endpoint, *args, **kwargs):
            if "/commits/" in endpoint:
                raise deliver.GitHubTransportError("read timeout")
            return gh.fake_github_api(endpoint, *args, **kwargs)
        self.api.side_effect = disconnect
        code, paused = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual(code, 11, paused)
        log_dir = self.db.parent / "runs" / paused["run_id"] / "logs"
        snapshot, = log_dir.glob("merge-review-diff-*.patch")
        original_calls = self.calls.read_bytes()
        snapshot.write_bytes(b"not reviewed")
        self.api.side_effect = gh.fake_github_api
        code, out = self._approve(paused)
        self.assertEqual(code, 1, out)
        self.assertIn("snapshot_missing_or_modified", out["deliver_error"])
        self.assertEqual(snapshot.read_bytes(), b"not reviewed")
        self.assertEqual(self.calls.read_bytes(), original_calls)
        self.assertFalse(gh.statuses or gh.merged_calls)

    def test_no_publish_still_checks_trusted_base_policy_and_blocks_auto_merge(self):
        gh = self._fixture()
        (gh.seed / ".omb-runner.json").write_text("{}\n")
        _git(gh.seed, "commit", "-qam", "candidate policy differs")
        _git(gh.seed, "push", "-q", "origin", "HEAD:feature/pr14")
        args = [*self.args, "--no-fix", "--no-publish-status", "--authorize"]
        code, error = self._run_cli([*args, "--auto-merge", "merge"])
        self.assertEqual(code, 2)
        self.assertIn("auto_merge_requires_published_status", error["error"])
        code, out = self._run_cli(args)
        self.assertEqual(code, 0, out)
        self.assertTrue(out["gate_summary"]["passed"])
        self.assertEqual(out["verification_plan"]["verification_specs"][0]["profile"], "codex-sol-62")
        self.assertEqual(len(json.loads(self.calls.read_text())), 3)  # Both finders and synthesis
        self.assertIsNone(out["deliver_publication"]["github_status"])
        self.assertFalse(gh.statuses or gh.merged_calls)

    def test_approval_rejects_changed_repair_and_preserves_local_work(self):
        gh = self._fixture(fail_until_fixed=True, touch_control_plane=True)
        before = gh.head_sha()
        code, paused = self._run_cli([*self.args, "--authorize"])
        self.assertEqual(code, 11, paused)
        checkout = Path(paused["repo_root"])
        self.assertNotEqual(_git(checkout, "rev-parse", "--git-common-dir"), str(gh.bare))
        (checkout / "app.py").write_text("unapproved change\n")
        _git(checkout, "update-index", "--assume-unchanged", "app.py")
        code, out = self._approve(paused)
        self.assertEqual(code, 1, out)
        self.assertIn("changed while awaiting approval", out["deliver_error"])
        self.assertEqual((checkout / "app.py").read_text(), "unapproved change\n")
        self.assertEqual(gh.head_sha(), before)
        self.assertFalse(gh.statuses or gh.merged_calls)

    def test_approval_rechecks_push_only_invariant_and_keeps_unpushed_commit(self):
        gh = self._fixture(fail_until_fixed=True, touch_control_plane=True, profile={
            "invariant_rules": [{"name": "guard", "scope": "push", "when_paths": ["app.py"],
                                 "commands": ["exit 13"]}],
        })
        before = gh.head_sha()
        code, paused = self._run_cli([*self.args, "--max-retries", "1", "--authorize"])
        self.assertEqual(code, 11, paused)
        code, out = self._approve(paused)
        self.assertEqual(code, 1, out)
        self.assertEqual(out["gate_summary"]["failures"][0]["exit_code"], 13)
        checkout = Path(out["repo_root"])
        self.assertNotEqual(_git(checkout, "rev-parse", "HEAD"), before)
        self.assertIn("return 42", (checkout / "app.py").read_text())
        self.assertEqual(gh.head_sha(), before)
        self.assertFalse(gh.merged_calls)

    def test_only_matching_github_origins_are_accepted(self):
        for value in ("https://token@github.com/owner/demo.git", "file:///tmp/other",
                      "https://github.com/other/demo", "git@github.com:owner/..", "--upload-pack=bad"):
            with self.assertRaises(deliver.DeliverError):
                deliver.resolve_target_repository(github_repo="owner/demo", origin_url=value)

    def test_unrelated_worktree_and_symlinks_are_never_removed(self):
        gh = self._fixture()
        original = gh.seed / "app.py"
        linked = gh.root / "linked"
        linked.symlink_to(gh.seed)
        for target in (gh.seed, linked):
            with self.assertRaises(deliver.DeliverError):
                deliver._remove_worktree_dir(gh.bare, target)
            self.assertTrue(original.is_file())

    def test_auto_merge_fails_closed_after_publishing_exact_candidate_statuses(self):
        gh = self._fixture()
        code, out = self._run_cli([*self.args, "--auto-merge", "squash", "--authorize"])
        self.assertEqual((code, out["state"]), (1, "BLOCKED"), out)
        self.assertTrue(out["gate_summary"]["passed"])
        self.assertEqual(out["deliver_error"], "auto_merge_base_binding_unavailable")
        self.assertEqual(out["deliver_publication"]["github_status"], "success")
        self.assertFalse(out["deliver_publication"]["merged"])
        identity = out["merge_candidate"]
        self.assertEqual([s["sha"] for s in gh.statuses], [identity["candidate_sha"]])
        self.assertFalse(gh.merged_calls)
        with closing(store.connect(self.db)) as conn:
            result = store.list_step_attempts(conn, out["run_id"])[-1]["result"]
        self.assertEqual(result["reason"], "auto_merge_base_binding_unavailable")

    def test_publication_rechecks_base_after_candidate_status(self):
        gh = self._fixture()
        def move_after_first_post(endpoint, *args, **kwargs):
            result = gh.fake_github_api(endpoint, *args, **kwargs)
            if endpoint.startswith(f"repos/{gh.repository}/statuses/") and len(gh.statuses) == 1:
                gh.advance_main()
            return result
        self.api.side_effect = move_after_first_post
        code, out = self._run_cli([*self.args, "--no-fix", "--authorize"])
        self.assertEqual((code, out["state"]), (1, "BLOCKED"), out)
        self.assertEqual([s["sha"] for s in gh.statuses], [out["merge_candidate"]["candidate_sha"]])

    def test_failed_container_start_leaves_repair_unpushed(self):
        gh = self._fixture(fail_until_fixed=True)
        remote_head = gh.head_sha()
        failed_commands = []
        real_command = deliver.integrations.run_verification_command

        def fail_container(command, **options):
            if command.startswith("docker run ") and "deliver-prepush" in options["log_path"].name:
                failed_commands.append(command)
                return 125, False
            return real_command(command, **options)

        with (patch.object(deliver.integrations, "run_verification_command", side_effect=fail_container),
              patch.object(subprocess, "run", wraps=subprocess.run) as commands):
            code, out = self._run_cli([*self.args, "--max-retries", "1", "--authorize"])
        self.assertEqual((code, out["state"]), (1, "BLOCKED"), out)
        self.assertEqual(gh.head_sha(), remote_head)
        self.assertTrue(failed_commands)
        for command in failed_commands:
            argv = shlex.split(command)
            name = argv[argv.index("--name") + 1]
            self.assertTrue(any(call.args[0] == ["docker", "rm", "-f", name]
                                for call in commands.call_args_list))
        self.assertIn("deliver_prepush_test_failed", str(out["gate_summary"]["failures"]))

    def test_resumed_publication_recovers_only_the_exact_closed_pr_receipt(self):
        self._assert_merge_reconciliation(wrong_base=False)

    def test_resumed_publication_rejects_identical_tree_on_a_different_base(self):
        self._assert_merge_reconciliation(wrong_base=True)

    def _assert_merge_reconciliation(self, *, wrong_base):
        gh = self._fixture()
        pull_endpoint = f"repos/{gh.repository}/pulls/{gh.pr}"
        def disconnect(endpoint, *args, **kwargs):
            if endpoint == pull_endpoint and len(gh.statuses) == 1:
                raise deliver.GitHubTransportError("response lost")
            return gh.fake_github_api(endpoint, *args, **kwargs)
        self.api.side_effect = disconnect
        code, paused = self._run_cli([*self.args, "--auto-merge", "squash", "--authorize"])
        self.assertEqual((code, paused["pause_reason"]), (11, "publication_uncertain"), paused)
        pull = gh.fake_github_api(pull_endpoint)
        _git(gh.seed, "checkout", "main")
        if wrong_base:
            _git(gh.seed, "commit", "--allow-empty", "-qm", "advance main without changing its tree")
        _git(gh.seed, "merge", "--squash", "feature/pr14")
        _git(gh.seed, "commit", "-qm", "squash PR 14")
        _git(gh.seed, "push", "origin", "main")
        merged = gh.base_sha()

        self.api.side_effect = lambda endpoint, *args, **kwargs: (
            {**pull, "state": "closed", "merged": True, "merge_commit_sha": merged}
            if endpoint == pull_endpoint else gh.fake_github_api(endpoint, *args, **kwargs))
        code, out = self._approve(paused)
        if wrong_base:
            self.assertEqual((code, out["state"]), (1, "BLOCKED"), out)
            self.assertIn("lineage", out["deliver_error"])
        else:
            self.assertEqual((code, out["state"]), (0, "DONE"), out)
            self.assertEqual(out["deliver_publication"]["merged_sha"], merged)
        self.assertEqual(len(gh.statuses), 1)
        self.assertFalse(gh.merged_calls)

    def test_local_worker_waits_for_verified_profile_and_refreshes_on_resume(self):
        self._fixture()
        path = Path(self.args[-1])
        data = json.loads(path.read_text())
        data["quota_groups"] = {"chatgpt-primary": {"blocked_until": 1200}, "google-primary": {"blocked_until": 1050}}
        data["profiles"]["codex-sol-62"]["blocked_until"] = 1300
        path.write_text(json.dumps(data))
        code, out = self._run_cli([*self.args, "--authorize"])
        self.assertEqual((code, out["state"], out.get("resume_after")), (10, "PAUSED_QUOTA", 1300), out)
        code, out = self._run_cli([*self.opts, "resume", "--run-id", out["run_id"]], now_val=1300)
        self.assertEqual((code, out["state"]), (0, "DONE"), out)

    def test_base_sync_recovers_between_git_merge_and_checkpoint(self):
        gh = self._fixture()
        old = gh.head_sha()
        gh.advance_main()
        original = deliver.clean_git
        def crash(repo, *args, **kwargs):
            proc = original(repo, *args, **kwargs)
            if args[:2] == ("merge", "--no-edit"):
                self.assertEqual(proc.returncode, 0)
                raise KeyboardInterrupt
            return proc
        with patch.object(deliver, "clean_git", side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self._run_cli([*self.args, "--run-id", "merge-gap", "--authorize"])
        with closing(store.connect(self.db)) as conn:
            intent = store.load_run(conn, "merge-gap")["context"]["deliver_base_sync"]
        self.assertNotIn("new_head", intent)
        self.assertEqual(gh.head_sha(), old)
        with patch.object(deliver, "_prepush_guards", wraps=deliver._prepush_guards) as guards:
            code, out = self._run_cli([*self.opts, "resume", "--run-id", "merge-gap"])
        self.assertTrue(guards.called)
        self.assertEqual((code, out["state"]), (0, "DONE"), out)

    def test_base_sync_recovers_interruption_inside_prepush_guard(self):
        gh = self._fixture()
        old = gh.head_sha()
        gh.advance_main()
        run_id = "guard-interrupted"
        with patch.object(deliver, "_prepush_guards", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._run_cli([*self.args, "--run-id", run_id, "--authorize"])
        self.assertEqual(gh.head_sha(), old)
        with closing(store.connect(self.db)) as conn:
            intent = store.load_run(conn, run_id)["context"]["deliver_base_sync"]
        self.assertTrue(intent["guards_pending"])
        with patch.object(deliver, "_prepush_guards", wraps=deliver._prepush_guards) as guards:
            code, out = self._run_cli([*self.opts, "resume", "--run-id", run_id])
        self.assertTrue(guards.called)
        self.assertEqual((code, out["state"]), (0, "DONE"), out)
        self.assertEqual(gh.head_sha(), intent["new_head"])

    def test_base_sync_and_repair_reconcile_lost_push_replies_without_retry(self):
        gh = self._fixture(fail_until_fixed=True)
        gh.advance_main()
        transport = self.transport.side_effect
        pushes = []

        def lost_reply(repo, *args, **kwargs):
            result = transport(repo, *args, **kwargs)
            if args[0] == "push":
                self.assertEqual(result.returncode, 0)
                pushes.append(gh.head_sha())
                if len(pushes) == 1:
                    raise subprocess.TimeoutExpired("push", 120)
                return subprocess.CompletedProcess(args, 1, "", "connection lost")
            return result

        self.transport.side_effect = lost_reply
        code, out = self._run_cli([*self.args, "--authorize"])
        self.assertEqual((code, out["state"]), (0, "DONE"), out)
        self.assertEqual(len(pushes), 2)
        self.assertNotEqual(*pushes)
        self.assertEqual(out["merge_candidate"]["head_sha"], pushes[-1])
        self.assertEqual(out["deliver_publication"]["status_scope"], "merge_candidate_only")
        self.assertEqual([s["sha"] for s in gh.statuses], [out["merge_candidate"]["candidate_sha"]])

    def test_unknown_push_pauses_until_operator_reconciliation(self):
        gh = self._fixture(fail_until_fixed=True)
        transport = self.transport.side_effect
        pushes = []

        def offline(repo, *args, **kwargs):
            if args[0] == "ls-remote":
                raise subprocess.TimeoutExpired("ls-remote", 120)
            result = transport(repo, *args, **kwargs)
            if args[0] == "push":
                pushes.append(gh.head_sha())
                raise subprocess.TimeoutExpired("push", 120)
            return result

        self.transport.side_effect = offline
        code, out = self._run_cli([*self.args, "--authorize"])
        self.assertEqual((code, out["pause_reason"]), (11, "push_uncertain"), out)
        self.transport.side_effect = transport
        code, out = self._approve(out)
        self.assertEqual((code, out["state"]), (0, "DONE"), out)
        self.assertEqual(pushes, [gh.head_sha()])
        self.assertEqual(sum(c.args[1] == "push" for c in self.transport.call_args_list), 1)

    def test_base_sync_recovers_push_interrupted_before_candidate_checkpoint(self):
        gh = self._fixture()
        original = gh.head_sha()
        base = gh.advance_main()
        push = deliver._push_commit_to_pr_branch
        def interrupt(*args, **kwargs):
            push(*args, **kwargs)
            raise KeyboardInterrupt
        with patch.object(deliver, "_push_commit_to_pr_branch", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._run_cli([*self.args, "--run-id", "base-sync-interrupted", "--authorize"])
        pushed = gh.head_sha()
        self.assertNotEqual(pushed, original)
        with closing(store.connect(self.db)) as conn:
            run = store.load_run(conn, "base-sync-interrupted")
            self.assertEqual(run["context"]["deliver_base_sync"]["new_head"], pushed)
        with patch.object(deliver, "_push_commit_to_pr_branch") as repeated:
            code, out = self._run_cli([*self.opts, "resume", "--run-id", "base-sync-interrupted"])
        repeated.assert_not_called()
        self.assertEqual((code, out["state"]), (0, "DONE"), out)
        self.assertEqual(out["merge_candidate"]["head_sha"], pushed)
        self.assertEqual(out["merge_candidate"]["base_sha"], base)

    def test_repair_replaces_candidate_with_ignored_artifacts(self):
        gh = self._fixture(fail_until_fixed=True)
        (gh.seed / ".gitignore").write_text("build/\n")
        _git(gh.seed, "add", ".gitignore")
        _git(gh.seed, "commit", "-qm", "ignore build output")
        _git(gh.seed, "push", "origin", "HEAD:feature/pr14")
        original = deliver.candidate_drift

        def write_build_output(ctx):
            candidate = Path(ctx["deliver_candidate_worktree"])
            (candidate / "build").mkdir(exist_ok=True)
            (candidate / "build/cache").write_text("generated")
            return original(ctx)

        with patch.object(deliver, "candidate_drift", side_effect=write_build_output):
            code, out = self._run_cli([*self.args, "--run-id", "ignored-artifacts", "--authorize"])
        self.assertEqual((code, out["state"]), (0, "DONE"), out)
        self.assertEqual(out["retry_count"], 1)

    def test_repair_approval_covers_gate_execution_modules(self):
        gh = self._fixture()
        previous = gh.head_sha()
        paths = [f"runner/src/omb_runner/{name}" for name in (
            "state_machine.py", "integrations.py", "merge_gui.py", "verifiers/code_test.py")]
        for name in paths:
            path = gh.seed / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# repair")
        _git(gh.seed, "add", "--", *paths)
        _git(gh.seed, "commit", "-qm", "modify gate")
        head = _git(gh.seed, "rev-parse", "HEAD")
        check = deliver.check_control_plane_changes(gh.seed, previous, head, [], None)
        self.assertEqual(set(check["paths"]), set(paths))
        self.assertTrue(check["requires_approval"])
        grant = {"approved": True, "sha": head, "paths": check["paths"], "fingerprint": check["fingerprint"]}
        self.assertFalse(deliver.check_control_plane_changes(gh.seed, previous, head, [], grant)["requires_approval"])

    def test_deliver_deep_review_fail_triggers_internal_fix_loop_push_reverify_and_records_friction(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gh = FakeGitHubFixture(root)
            initial_head = gh.head_sha()
            cat, readiness = _write_catalog(root / "catalog.json")
            mode_file = root / "mode.json"
            mode_file.write_text(json.dumps({"fail_until_fixed": True}), encoding="utf-8")
            env_dump = root / "env.json"
            mock_codex = _write_exec(root / "mock-codex", _mock_codex_script(mode_file, env_dump))
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"

            with patch.object(deliver, "github_api", side_effect=gh.fake_github_api), \
                 patch.dict(os.environ, {"OMB_CODEX_BIN": mock_codex, "GH_TOKEN": "ghp_secret1", "GITHUB_TOKEN": "ghp_secret2"}):
                code, out = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(state_dir),
                    "deliver", "--pr", "14",
                    "--github-repo", gh.repository,
                    "--origin-url", str(gh.bare),
                    "--catalog", str(cat),
                    "--readiness", str(readiness),
                    "--max-retries", "2",
                    "--authorize",
                ])

            self.assertEqual(code, 0, out)
            self.assertEqual(out["state"], "DONE")
            self.assertEqual(out["retry_count"], 1)
            self.assertNotEqual(gh.head_sha(), initial_head)
            self.assertEqual(out["deliver_publication"]["github_status"], "success")
            self.assertFalse(out["deliver_publication"]["merged"])

            # Both worker and verifier had GH_TOKEN/GITHUB_TOKEN stripped
            env_records = json.loads(env_dump.read_text())
            self.assertTrue(any(not r["is_verifier"] for r in env_records))
            self.assertTrue(any(r["is_verifier"] for r in env_records))
            for rec in env_records:
                self.assertIsNone(rec["GH_TOKEN"])
                self.assertIsNone(rec["GITHUB_TOKEN"])

            # Phase 2 automatically recorded deep_review_blocker observation
            with closing(store.connect(db_path)) as conn:
                rows = conn.execute(
                    "SELECT kind, target_surface, signature_key, pr_number FROM friction_observations WHERE run_id = ?",
                    (out["run_id"],),
                ).fetchall()
            self.assertTrue(any(
                r["kind"] == "deep_review_blocker"
                and r["target_surface"] == "repo-invariant"
                and "schema-contract-mismatch" in r["signature_key"]
                and r["pr_number"] == 14
                for r in rows
            ))

    def test_deliver_pauses_before_push_on_unapproved_control_plane_edit(self):
        gh = self._fixture(fail_until_fixed=True, touch_control_plane=True)
        initial_head = gh.head_sha()
        code, out = self._run_cli([*self.args, "--authorize"])
        self.assertEqual(code, 11, out)
        self.assertEqual(out["state"], "PAUSED_APPROVAL")
        self.assertEqual(out["pause_reason"], "control_plane_change_requires_approval")
        self.assertEqual(gh.head_sha(), initial_head)

        code2, out2 = self._run_cli([
            *self.opts, "approve", "--run-id", out["run_id"], "--note", "approved config edit", "--run-now",
        ])
        self.assertEqual(code2, 0, out2)
        self.assertEqual(out2["state"], "DONE")
        self.assertNotEqual(gh.head_sha(), initial_head)

    def test_deliver_auto_merges_advanced_main_without_consuming_fix_retry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gh = FakeGitHubFixture(root)
            newer_main = gh.advance_main("README.md", "updated main\n")
            cat, readiness = _write_catalog(root / "catalog.json")
            mode_file = root / "mode.json"
            mode_file.write_text(json.dumps({"fail_until_fixed": False}), encoding="utf-8")
            env_dump = root / "env.json"
            mock_codex = _write_exec(root / "mock-codex", _mock_codex_script(mode_file, env_dump))
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"

            with patch.object(deliver, "github_api", side_effect=gh.fake_github_api), \
                 patch.dict(os.environ, {"OMB_CODEX_BIN": mock_codex}):
                code, out = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(state_dir),
                    "deliver", "--pr", "14",
                    "--github-repo", gh.repository,
                    "--origin-url", str(gh.bare),
                    "--catalog", str(cat),
                    "--readiness", str(readiness),
                    "--authorize",
                ])

            self.assertEqual(code, 0, out)
            self.assertEqual(out["state"], "DONE")
            self.assertEqual(out["retry_count"], 0)
            self.assertEqual(out["merge_candidate"]["base_sha"], newer_main)
            # PR branch now has newer_main as ancestor via merge commit (no force-push)
            self.assertEqual(_git(gh.bare, "merge-base", newer_main, gh.head_sha()), newer_main)

    def test_deliver_quota_429_pauses_and_resumes_with_intact_worktrees(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gh = FakeGitHubFixture(root)
            cat, readiness = _write_catalog(root / "catalog.json")
            mode_file = root / "mode.json"
            mode_file.write_text(json.dumps({"fail_until_fixed": False, "quota_once": True}), encoding="utf-8")
            env_dump = root / "env.json"
            mock_codex = _write_exec(root / "mock-codex", _mock_codex_script(mode_file, env_dump))
            state_dir = root / "state"
            db_path = state_dir / "runner.sqlite3"

            with patch.object(deliver, "github_api", side_effect=gh.fake_github_api), \
                 patch.dict(os.environ, {"OMB_CODEX_BIN": mock_codex}):
                code, out = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(state_dir),
                    "deliver", "--pr", "14",
                    "--github-repo", gh.repository,
                    "--origin-url", str(gh.bare),
                    "--catalog", str(cat),
                    "--readiness", str(readiness),
                    "--authorize",
                ], now_val=1000)
                self.assertEqual(code, 10, out)
                self.assertEqual(out["state"], "PAUSED_QUOTA")
                self.assertTrue((state_dir / "deliver" / out["run_id"] / "candidate-ro").is_dir())

                # Resume after cooldown
                resume_at = (out["resume_after"] or 1000) + 10
                code2, out2 = self._run_cli([
                    "--db", str(db_path), "--state-dir", str(state_dir),
                    "resume", "--run-id", out["run_id"],
                ], now_val=resume_at)
                self.assertEqual(code2, 0, out2)
                self.assertEqual(out2["state"], "DONE")

    def test_deliver_scrubs_runner_env_in_prepush_and_preserves_unpushed_fix_commit(self):
        gh = self._fixture(fail_until_fixed=True)
        (gh.seed / "test_app.py").write_text(
            "import os, unittest\nfrom app import value\n\nclass AppTests(unittest.TestCase):\n"
            "    def test_env_clean(self):\n        self.assertIsNone(os.environ.get('OMB_RUNNER_GATE_TIMEOUT_SEC'))\n"
            "    def test_value(self):\n        self.assertGreaterEqual(value(), 1)\n",
            encoding="utf-8",
        )
        _git(gh.seed, "add", "test_app.py")
        _git(gh.seed, "commit", "-q", "-m", "check env isolation")
        _git(gh.seed, "push", "-q", "origin", "feature/pr14:refs/heads/feature/pr14")

        with patch.dict(os.environ, {"OMB_RUNNER_GATE_TIMEOUT_SEC": "1800"}):
            code, out = self._run_cli([*self.args, "--max-retries", "2", "--authorize"])
        self.assertEqual(code, 0, out)
        self.assertEqual(out["state"], "DONE")
        self.assertEqual(out["retry_count"], 1)

    def test_sync_candidate_survives_github_pr_api_lag_after_push(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gh = FakeGitHubFixture(root)
            stale_head = gh.head_sha()
            # Push a newer commit to bare origin, then simulate 2 stale REST API responses
            _git(gh.seed, "checkout", "-q", "feature/pr14")
            (gh.seed / "app.py").write_text("def value():\n    return 42\n", encoding="utf-8")
            _git(gh.seed, "add", "app.py")
            _git(gh.seed, "commit", "-q", "-m", "newer push")
            _git(gh.seed, "push", "-q", "origin", "feature/pr14:refs/heads/feature/pr14")
            fresh_head = gh.head_sha()
            self.assertNotEqual(fresh_head, stale_head)

            calls = {"pull": 0}
            def lagging_api(endpoint: str, *args: str, timeout: int = 30):
                res = gh.fake_github_api(endpoint, *args, timeout=timeout)
                if endpoint == f"repos/{gh.repository}/pulls/{gh.pr}":
                    calls["pull"] += 1
                    if calls["pull"] <= 2:
                        res["head"]["sha"] = stale_head
                        res["merge_commit_sha"] = None
                return res

            cfg = RunnerConfig(state_dir=root / "state")
            with patch.object(deliver, "github_api", side_effect=lagging_api):
                synced = deliver.sync_candidate(
                    cfg, root / "state", "run-lag",
                    pr=gh.pr, repository=gh.repository, owner=gh.owner,
                    origin_url=str(gh.bare), base_ref="main",
                    no_fix=False, authorized=True, poll_attempts=5, sleep_fn=lambda _s: None,
                )
            self.assertEqual(synced["status"], "ready")
            self.assertEqual(synced["candidate"].head, fresh_head)
            self.assertGreaterEqual(calls["pull"], 3)

    def test_cli_timeout_env_override_and_test_sanitization(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            with patch.dict(os.environ, {"OMB_RUNNER_CLI_TIMEOUT_SEC": "1800"}):
                cfg = RunnerConfig.from_env(state_dir=state_dir)
            self.assertEqual(cfg.default_cli_timeout_sec, 1800)
            sanitized = deliver.sanitized_test_env_overrides(state_dir)
            self.assertIn("OMB_RUNNER_CLI_TIMEOUT_SEC", sanitized)
            self.assertIsNone(sanitized["OMB_RUNNER_CLI_TIMEOUT_SEC"])



def install_test_reviewer(case):
    """Use an isolated review process with only the fixture model and local Git transport."""
    from omb_runner import trusted_review
    runtime = Path(case.enterContext(tempfile.TemporaryDirectory())).resolve()
    root = Path(__file__).resolve().parents[2]
    entry = runtime / "runner/bin/omb-runner"
    entry.parent.mkdir(parents=True)
    (runtime / "runner/src").symlink_to(root / "runner/src", target_is_directory=True)
    (runtime / "common-tools").symlink_to(root / "common-tools", target_is_directory=True)
    (runtime / "model-selector").symlink_to(root / "model-selector", target_is_directory=True)
    entry.write_text(f"""
import os, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, {str(root / "runner/src")!r})
from omb_runner import cli, cli_runner
if not set(sys.argv) & {{"review", "status", "resume", "approve"}}:
    raise RuntimeError("not a test review")
model = Path(os.environ["OMB_CODEX_BIN"]).resolve()
db = Path(sys.argv[sys.argv.index("--db") + 1]).resolve()
if not model.is_relative_to(db.parents[5]) or model.name not in ("mock-model", "model"):
    raise RuntimeError("review needs the local fixture executable")
os.environ.update(OMB_IGNORE_HOST_ENV="1", GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1",
                  GIT_CONFIG_GLOBAL=os.devnull)
with patch.object(cli_runner, "_host_memory_pressure_level", return_value=1):
    sys.exit(cli.main())
""")
    def resolve(ctx, directory, base):
        model = Path(os.environ["OMB_CODEX_BIN"]).resolve()
        case.assertTrue(model.is_relative_to(directory.resolve().parents[4]))
        return runtime, base
    case.enterContext(patch.object(trusted_review, "_runtime", side_effect=resolve))


if __name__ == "__main__":
    unittest.main()
