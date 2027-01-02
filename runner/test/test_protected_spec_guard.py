from contextlib import closing
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import repo_profile, state_machine, store, verifiers
from omb_runner.adapters import CliResult
from omb_runner.config import RUNNER_ROOT, RunnerConfig


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=check,
    )


def _init_repo(repo: Path, initial_files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    for rel, content in initial_files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", head)
    return head


def _commit_file(repo: Path, rel: str, content: str, message: str = "update") -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _create_run_at_gating(
    conn,
    *,
    run_id: str,
    repo: Path,
    base_sha: str,
    current_sha: str,
    write_paths: list[str],
    extra_ctx: dict | None = None,
) -> dict:
    ctx = {
        "schema_version": 1,
        "task_snapshot": {
            "write_paths": write_paths,
            "resources": [],
            "verification": [],
        },
        "verification_specs": [],
        "verification_results": {},
    }
    if extra_ctx:
        ctx.update(extra_ctx)
    run = store.create_run(
        conn,
        run_id=run_id,
        plan_id="plan-spec-guard",
        task_id="task-spec",
        repo_root=str(repo),
        base_sha=base_sha,
        context=ctx,
        authorized=True,
        max_retries=0,
        now=1000,
    )
    for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
        run = store.commit_step(
            conn,
            run_id,
            next_state=st,
            reason="fixture",
            context=run["context"],
            current_sha=current_sha,
            now=1000,
        )
    return run


class ProtectedSpecGuardTests(IsolatedRunnerTestCase):
    def _lagrangian_profiles(self):
        # Exercise the tracked example and operator lookup without reading the
        # user's ignored state/repo-profiles/lagrangian.json.
        example = RUNNER_ROOT / "profiles" / "lagrangian.example.json"
        raw = example.read_bytes()
        yield repo_profile._validate_profile_dict(json.loads(raw), example)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = RunnerConfig.from_env(state_dir=root / "state", db_path=root / "state/db")
            local = config.state_dir / "repo-profiles" / "lagrangian.json"
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(raw)
            yield repo_profile.load_operator_profile(config, root / "lagrangian")

    def test_profile_validation_glob_matching_and_lagrangian_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            bad_profile = tmp / ".omb-runner.json"
            bad_profile.write_text(json.dumps({"protected_spec_paths": "openspec/**"}), encoding="utf-8")
            config = RunnerConfig.from_env(state_dir=tmp / "state", db_path=tmp / "state" / "runner.sqlite3")
            with self.assertRaises(ValueError):
                repo_profile.load_repo_profile(config, tmp)

            bad_profile.write_text(json.dumps({"protected_spec_paths": ["openspec/specs/**", "  "]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                repo_profile.load_repo_profile(config, tmp)

            patterns = ["openspec/specs/**", "openspec/changes/**/specs/**/*.md"]
            profile = {"protected_spec_paths": patterns}
            matched = repo_profile.match_protected_spec_paths(
                profile,
                [
                    "openspec/specs/reader/spec.md",
                    "openspec/changes/add-responsive-reader/specs/responsive-reader/spec.md",
                    "openspec/changes/add-responsive-reader/specs/spec.md",
                    "openspec/changes/add-responsive-reader/proposal.md",
                    "openspec/changes/add-responsive-reader/tasks.md",
                    "src/app.py",
                ],
            )
            self.assertEqual(
                matched,
                [
                    "openspec/changes/add-responsive-reader/specs/responsive-reader/spec.md",
                    "openspec/changes/add-responsive-reader/specs/spec.md",
                    "openspec/specs/reader/spec.md",
                ],
            )

        for validated in self._lagrangian_profiles():
            self.assertEqual(
                validated.get("protected_spec_paths"),
                ["openspec/specs/**", "openspec/changes/**/specs/**/*.md"],
            )

    def test_modifying_existing_protected_spec_pauses_then_approve_reaches_done_and_passes_verify_push(self):
        self._check_spec_approval()

    def test_clean_crlf_checkout_approves_the_same_lf_blob_seen_by_verify_push(self):
        self._check_spec_approval(crlf=True)

    def test_spec_edited_while_paused_needs_fresh_approval_at_the_same_sha(self):
        self._check_spec_approval(crlf=True, edit_while_paused=True)

    def _check_spec_approval(self, *, crlf=False, edit_while_paused=False):
        spec_rel = "openspec/changes/add-responsive-reader/specs/responsive-reader/spec.md"
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            repo = tmp / "repo"
            state_dir = tmp / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig.from_env(state_dir=state_dir, db_path=db_path)

            base_sha = _init_repo(
                repo,
                {
                    ".omb-runner.json": json.dumps({
                        "branch_base_ref": "origin/main",
                        "protected_spec_paths": [
                            "openspec/specs/**",
                            "openspec/changes/**/specs/**/*.md",
                        ],
                    }),
                    "src/app.py": "def value():\n    return 1\n",
                    spec_rel: "# Spec\n\nOriginal requirement.\n",
                    **({".gitattributes": "*.md text eol=crlf\n"} if crlf else {}),
                },
            )
            head_sha = _commit_file(repo, spec_rel, "# Spec\n\nModified requirement.\n", "modify spec")
            if crlf:
                (repo / spec_rel).unlink()
                _git(repo, "checkout", "--", spec_rel)
                eol = _git(repo, "ls-files", "--eol", "--", spec_rel).stdout.split()
                self.assertEqual(eol[:2], ["i/lf", "w/crlf"])
                self.assertFalse(_git(repo, "status", "--porcelain").stdout)

            with closing(store.connect(db_path)) as conn:
                _create_run_at_gating(
                    conn,
                    run_id="run-spec-mod",
                    repo=repo,
                    base_sha=base_sha,
                    current_sha=head_sha,
                    write_paths=[spec_rel],
                )
                paused = state_machine.drive(conn, config, "run-spec-mod", now_fn=lambda: 1100)
                self.assertEqual(paused["state"], "PAUSED_APPROVAL")
                self.assertEqual(paused["pause_reason"], "spec_change_requires_approval")
                self.assertIn(spec_rel, paused["question"])
                self.assertIn("omb-runner approve --run-id run-spec-mod --run-now", paused["question"])

                if edit_while_paused:
                    (repo / spec_rel).write_bytes(b"Another requirement.\r\n")
                approved = state_machine.approve_run(
                    conn,
                    config,
                    "run-spec-mod",
                    note="Reviewed philosophy change",
                    run_now=True,
                    now_fn=lambda: 1200,
                )
                if edit_while_paused:
                    self.assertEqual(approved["state"], "PAUSED_APPROVAL")
                    self.assertEqual(approved["pause_reason"], "spec_change_requires_approval")
                    ctx = store.load_run(conn, "run-spec-mod")["context"]
                    self.assertNotEqual(ctx["pending_spec_approval"]["fingerprint"],
                                        ctx["spec_change_approval"]["fingerprint"])
                    return
                self.assertEqual(approved["state"], "DONE")
                run_row = store.load_run(conn, "run-spec-mod")
                approval_rec = run_row["context"].get("spec_change_approval")
                self.assertIsInstance(approval_rec, dict)
                self.assertTrue(approval_rec["approved"])
                self.assertEqual(approval_rec["paths"], [spec_rel])
                self.assertEqual(approval_rec["sha"], head_sha)
                self.assertEqual(approval_rec["note"], "Reviewed philosophy change")

                push_res = state_machine.verify_push(conn, config, repo_root=str(repo), sha=head_sha)
                self.assertTrue(push_res["passed"], push_res)
                self.assertEqual(push_res["status"], "ok")
                self.assertEqual(push_res["protected_spec_approval"]["paths"], [spec_rel])
                self.assertEqual(push_res["protected_spec_approval"]["run_id"], "run-spec-mod")

    def test_approval_invalidated_on_newer_spec_edit_and_verify_push_blocks_unapproved(self):
        spec_rel = "openspec/specs/responsive-reader/spec.md"
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            repo = tmp / "repo"
            state_dir = tmp / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig.from_env(state_dir=state_dir, db_path=db_path)

            base_sha = _init_repo(
                repo,
                {
                    ".omb-runner.json": json.dumps({
                        "branch_base_ref": "origin/main",
                        "protected_spec_paths": ["openspec/specs/**"],
                    }),
                    spec_rel: "# Spec\n\nv1\n",
                },
            )
            sha1 = _commit_file(repo, spec_rel, "# Spec\n\nv2\n", "edit spec v2")
            fp1 = state_machine._compute_spec_change_fingerprint(repo, [spec_rel], commit_sha=sha1)

            # New commit edits the protected spec again; prior approval from sha1 must NOT satisfy sha2.
            sha2 = _commit_file(repo, spec_rel, "# Spec\n\nv3\n", "edit spec v3")

            with closing(store.connect(db_path)) as conn:
                _create_run_at_gating(
                    conn,
                    run_id="run-stale-approval",
                    repo=repo,
                    base_sha=base_sha,
                    current_sha=sha2,
                    write_paths=[spec_rel],
                    extra_ctx={
                        "spec_change_approval": {
                            "approved": True,
                            "approved_at": 1000,
                            "paths": [spec_rel],
                            "fingerprint": fp1,
                            "sha": sha1,
                        }
                    },
                )
                paused = state_machine.drive(conn, config, "run-stale-approval", now_fn=lambda: 1100)
                self.assertEqual(paused["state"], "PAUSED_APPROVAL")
                self.assertEqual(paused["pause_reason"], "spec_change_requires_approval")
                self.assertIn(spec_rel, paused["question"])

                # Simulate a DONE run at sha2 that lacks a valid spec_change_approval.
                _create_run_at_gating(
                    conn,
                    run_id="run-unapproved-done",
                    repo=repo,
                    base_sha=base_sha,
                    current_sha=sha2,
                    write_paths=[spec_rel],
                    extra_ctx={"gate_summary": {"checks": {"repo_status": {"head": sha2, "dirty": False}}}},
                )
                run_row = store.load_run(conn, "run-unapproved-done")
                store.commit_step(
                    conn,
                    "run-unapproved-done",
                    next_state="DONE",
                    reason="fixture_bypass",
                    context=run_row["context"],
                    current_sha=sha2,
                    now=1101,
                )

                push_res = state_machine.verify_push(conn, config, repo_root=str(repo), sha=sha2)
                self.assertFalse(push_res["passed"])
                self.assertEqual(push_res["status"], "blocked")
                self.assertEqual(push_res["reason"], "protected_spec_change_unapproved")
                self.assertEqual(push_res["protected_spec_paths"], [spec_rel])

    def test_adding_brand_new_spec_and_editing_non_spec_does_not_false_pause(self):
        new_spec_rel = "openspec/changes/new-proposal/specs/new-cap/spec.md"
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            repo = tmp / "repo"
            state_dir = tmp / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig.from_env(state_dir=state_dir, db_path=db_path)

            base_sha = _init_repo(
                repo,
                {
                    ".omb-runner.json": json.dumps({
                        "branch_base_ref": "origin/main",
                        "protected_spec_paths": [
                            "openspec/specs/**",
                            "openspec/changes/**/specs/**/*.md",
                        ],
                    }),
                    "src/app.py": "def value():\n    return 1\n",
                },
            )
            _commit_file(repo, new_spec_rel, "# New Spec\n", "add brand-new spec")
            head_sha = _commit_file(repo, "src/app.py", "def value():\n    return 2\n", "update app")

            with closing(store.connect(db_path)) as conn:
                _create_run_at_gating(
                    conn,
                    run_id="run-new-spec",
                    repo=repo,
                    base_sha=base_sha,
                    current_sha=head_sha,
                    write_paths=[new_spec_rel, "src/app.py"],
                )
                done = state_machine.drive(conn, config, "run-new-spec", now_fn=lambda: 1100)
                self.assertEqual(done["state"], "DONE")
                self.assertIsNone(done["pause_reason"])

                push_res = state_machine.verify_push(conn, config, repo_root=str(repo), sha=head_sha)
                self.assertTrue(push_res["passed"])
                self.assertEqual(push_res["status"], "ok")

    def test_deleting_existing_protected_spec_pauses_and_approve_allows_push(self):
        spec_rel = "openspec/specs/core/spec.md"
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            repo = tmp / "repo"
            state_dir = tmp / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig.from_env(state_dir=state_dir, db_path=db_path)

            base_sha = _init_repo(
                repo,
                {
                    ".omb-runner.json": json.dumps({
                        "branch_base_ref": "origin/main",
                        "protected_spec_paths": ["openspec/specs/**"],
                    }),
                    spec_rel: "# Core Spec\n",
                },
            )
            _git(repo, "rm", "-q", spec_rel)
            _git(repo, "commit", "-q", "-m", "delete core spec")
            head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            with closing(store.connect(db_path)) as conn:
                _create_run_at_gating(
                    conn,
                    run_id="run-del-spec",
                    repo=repo,
                    base_sha=base_sha,
                    current_sha=head_sha,
                    write_paths=[spec_rel],
                )
                paused = state_machine.drive(conn, config, "run-del-spec", now_fn=lambda: 1100)
                self.assertEqual(paused["state"], "PAUSED_APPROVAL")
                self.assertEqual(paused["pause_reason"], "spec_change_requires_approval")
                self.assertIn(spec_rel, paused["question"])

                approved = state_machine.approve_run(conn, config, "run-del-spec", run_now=True, now_fn=lambda: 1200)
                self.assertEqual(approved["state"], "DONE")

                push_res = state_machine.verify_push(conn, config, repo_root=str(repo), sha=head_sha)
                self.assertTrue(push_res["passed"])
                self.assertEqual(push_res["status"], "ok")

    def test_review_spec_context_rules_validation_and_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            config = RunnerConfig.from_env(state_dir=tmp / "state", db_path=tmp / "state" / "runner.sqlite3")
            profile_file = tmp / ".omb-runner.json"

            for bad_payload in (
                {"review_spec_context_rules": "invalid"},
                {"review_spec_context_rules": [{}]},
                {"review_spec_context_rules": [{"when_paths": [], "spec_paths": ["openspec/specs/**"]}]},
                {"review_spec_context_rules": [{"when_paths": ["src/**"], "spec_paths": []}]},
                {"review_spec_context_rules": [{"when_paths": ["src/**"], "spec_paths": ["openspec/**"], "max_total_chars": 0}]},
            ):
                profile_file.write_text(json.dumps(bad_payload), encoding="utf-8")
                with self.assertRaises(ValueError):
                    repo_profile.load_repo_profile(config, tmp)

            # Verify valid rules, total cap truncation notice, and symlink exclusion.
            repo = tmp / "repo"
            (repo / "openspec" / "specs" / "a").mkdir(parents=True)
            (repo / "openspec" / "specs" / "b").mkdir(parents=True)
            (repo / "openspec" / "specs" / "a" / "spec.md").write_text("A" * 500, encoding="utf-8")
            (repo / "openspec" / "specs" / "b" / "spec.md").write_text("B" * 500, encoding="utf-8")
            outside = tmp / "secret.md"
            outside.write_text("SECRET", encoding="utf-8")
            (repo / "openspec" / "specs" / "a" / "link.md").symlink_to(outside)

            profile = {
                "review_spec_context_rules": [
                    {
                        "name": "reader_specs",
                        "when_paths": ["tools/flow-reader/**"],
                        "spec_paths": ["openspec/specs/**/*.md"],
                        "max_chars_per_file": 300,
                        "max_total_chars": 450,
                    }
                ]
            }
            # Non-matching touched paths return empty excerpt.
            self.assertEqual(
                repo_profile.load_review_spec_context_excerpt(repo, profile, ["crates/foo/src/lib.rs"]),
                "",
            )
            self.assertEqual(
                repo_profile.load_review_spec_context_excerpt(repo, profile, [" tools/flow-reader/index.js"]),
                "",
            )
            excerpt = repo_profile.load_review_spec_context_excerpt(
                repo, profile, ["tools/flow-reader/web/rendering/annotations.js"]
            )
            self.assertIn("### openspec/specs/a/spec.md", excerpt)
            self.assertIn("TRUNCATED", excerpt)
            self.assertIn("SPEC CONTEXT TRUNCATED", excerpt)
            self.assertIn("openspec/specs/b/spec.md", excerpt)
            self.assertNotIn("SECRET", excerpt)

        for validated in self._lagrangian_profiles():
            rules = validated.get("review_spec_context_rules") or []
            self.assertTrue(any(r.get("name") == "reader_specs" for r in rules))

    def test_code_review_deep_auto_injects_matching_openspec_and_blocker_instruction(self):
        spec_rel = "openspec/changes/add-responsive-reader/specs/responsive-reader/spec.md"
        code_rel = "tools/flow-reader/web/rendering/annotations.js"
        spec_body = (
            "# Responsive Reader Spec\n\n"
            "Side footnotes MUST render only in outer viewport margin and NEVER shrink reading body width.\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            repo = tmp / "repo"
            state_dir = tmp / "state"
            db_path = state_dir / "runner.sqlite3"
            config = RunnerConfig.from_env(state_dir=state_dir, db_path=db_path)

            base_sha = _init_repo(
                repo,
                {
                    ".omb-runner.json": json.dumps({
                        "branch_base_ref": "origin/main",
                        "review_spec_context_rules": [
                            {
                                "name": "reader_specs",
                                "when_paths": ["tools/flow-reader/**"],
                                "spec_paths": ["openspec/changes/**/specs/**/*.md"],
                            }
                        ],
                    }),
                    spec_rel: spec_body,
                    code_rel: "export const mode = 'margin-only';\n",
                },
            )
            # Modify ONLY code_rel (do NOT touch spec.md!).
            head_sha = _commit_file(repo, code_rel, "export const mode = 'shrink-body';\n", "change code only")

            captured_prompts: dict[str, str] = {}

            def fake_run_cli(_config, _run, step_name, _cand, prompt, _attempt, _now_fn):
                captured_prompts[step_name] = prompt
                if step_name.endswith(":finder1"):
                    out = {"role": "finder1", "verdict": "pass", "findings": [], "checked_sha": head_sha, "evidence": [code_rel], "unverified_items": [], "next_action": None}
                elif step_name.endswith(":finder2"):
                    out = {"role": "finder2", "verdict": "pass", "findings": [], "checked_sha": head_sha, "evidence": [code_rel], "unverified_items": [], "next_action": None}
                else:
                    out = {"role": "code-reviewer", "verdict": "pass", "findings": [], "checked_sha": head_sha, "evidence": [code_rel], "unverified_items": [], "next_action": None}
                return 1000, 1001, CliResult(
                    status="ok",
                    exit_code=0,
                    session_id=None,
                    structured_output=out,
                    stdout_log_path=None,
                    stderr_log_path=None,
                    error_detail=None,
                    retry_after_sec=None,
                )

            with closing(store.connect(db_path)) as conn:
                run = _create_run_at_gating(
                    conn,
                    run_id="run-spec-inject",
                    repo=repo,
                    base_sha=base_sha,
                    current_sha=head_sha,
                    write_paths=[code_rel],
                )
                ctx = dict(run["context"])
                ctx["task_snapshot"]["goal"] = "Update annotation layout"
                ctx["task_snapshot"]["acceptance"] = ["Preserve margin-only layout"]
                spec = {"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": False, "required": True, "skip_synth_on_clean_pass": False}
                cand = {"executor": "codex", "id": "mock-prof", "model": "mock-model", "quota_group": "mock-qg"}

                with patch.object(verifiers, "_run_fresh_verifier_cli", side_effect=fake_run_cli):
                    _attempts, status, _detail = verifiers._run_code_review_deep(
                        conn,
                        config,
                        run,
                        ctx,
                        spec,
                        pick_candidate_fn=lambda _ctx, _spec: cand,
                        next_attempt_fn=lambda _conn, _rid, _step: 1,
                        now_fn=lambda: 1000,
                    )

                self.assertEqual(status, "done")
                self.assertEqual(
                    set(captured_prompts.keys()),
                    {
                        "verify:code-reviewer:finder1",
                        "verify:code-reviewer:finder2",
                        "verify:code-reviewer:synth",
                    },
                )
                for key in ("verify:code-reviewer:finder1", "verify:code-reviewer:finder2", "verify:code-reviewer:synth"):
                    prompt = captured_prompts[key]
                    self.assertIn(f"### {spec_rel}", prompt)
                    self.assertIn("NEVER shrink reading body width", prompt)
                    self.assertIn("BLOCKER", prompt)
                self.assertIn("review_spec_context", captured_prompts["verify:code-reviewer:finder1"])
                self.assertIn("review_spec_context", captured_prompts["verify:code-reviewer:synth"])


if __name__ == "__main__":
    unittest.main()
