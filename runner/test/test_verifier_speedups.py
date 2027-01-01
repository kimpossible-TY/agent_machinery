"""Tests for parallel specialized verifiers, clean-pass synthesizer skip, and scoped unittest reruns."""
from contextlib import closing
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import state_machine, store, verifiers
from omb_runner.adapters.base import CliResult
from omb_runner.config import RunnerConfig


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(repo: Path) -> tuple[str, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "init")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "touch")
    head = _git(repo, "rev-parse", "HEAD")
    return base, head


class VerifierSpeedupTests(IsolatedRunnerTestCase):
    def test_parallel_transient_retries_exclude_both_profiles_then_reset(self):
        self._exercise_parallel(transient=True)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_parallel_specialized_verifiers_run_concurrently_and_merge_results(self):
        self._exercise_parallel(transient=False)

    def _exercise_parallel(self, *, transient):
        from omb_runner.verifiers.common import retry_provider
        from types import SimpleNamespace
        repo = self.root / "repo"
        base, head = _init_repo(repo)
        db_path = self.root / "state" / "runner.sqlite3"
        cfg = RunnerConfig(state_dir=self.root / "state", db_path=db_path, max_parallel_verifiers=2)
        barrier = threading.Barrier(2, timeout=5)
        ran_roles: list[str] = []

        def fake_specialized(_conn, _cfg, _run, local_ctx, spec, **_kwargs):
            role = spec["role"]
            # Both specs must enter concurrently to pass the barrier.
            barrier.wait()
            if transient:
                error = SimpleNamespace(status="transient_error")
                self.assertTrue(retry_provider(cfg, "par-spec-1", local_ctx, role, {"id": "p1"}, error, 1001))
                return [], "retry", None
            ran_roles.append(role)
            local_ctx.setdefault("readiness_write_failures", []).append({"role": role})
            vmap = dict(local_ctx.get("verification_results") or {})
            vmap[role] = {"role": role, "verdict": "pass", "findings": [], "checked_sha": head}
            local_ctx["verification_results"] = vmap
            return [], "done", None

        with closing(store.connect(db_path)) as conn:
            run = store.create_run(
                conn,
                run_id="par-spec-1",
                plan_id="p",
                task_id="t",
                repo_root=str(repo),
                base_sha=base,
                max_retries=1,
                context={
                    "readiness_write_failures": [{"role": "earlier"}],
                    "task_snapshot": {"goal": "g", "write_paths": ["app.py"], "acceptance": ["ok"], "verification": []},
                    "candidates": [{"id": "p1", "executor": "agy", "model": "m1", "effort": "high", "environment": "local", "quota_group": "g1"}],
                    "verification_specs": [
                        {"role": "code-reviewer", "strategy": "code-review-deep", "read_only": True, "resources": [], "required": True},
                        {"role": "code-tester", "strategy": "code-test-isolated", "read_only": False, "resources": [], "required": True},
                    ],
                },
                now=1000,
            )
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture", context=run["context"], current_sha=head, now=1000)

            with patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
                after = state_machine._handle_verifying(conn, cfg, run, lambda: 1001)
                if transient:
                    self.assertEqual(after["state"], "VERIFYING")
                    self.assertEqual(after["context"]["verifier_transient_retries"],
                                     {"code-reviewer:p1": 1, "code-tester:p1": 1})
                    again = state_machine._handle_verifying(conn, cfg, after, lambda: 1002)
                    ctx = again["context"]
                    self.assertEqual(ctx["verifier_exclusions"], {"code-reviewer": ["p1"], "code-tester": ["p1"]})
                    ctx["verifier_timeout_fallbacks"] = {"code-tester": 1}
                    state_machine._reset_verifier_round(ctx)
                    for key in ("verifier_exclusions", "verifier_transient_retries", "verifier_timeout_fallbacks"):
                        self.assertNotIn(key, ctx)
                    return

            self.assertEqual(after["state"], "GATING")
            self.assertCountEqual([f["role"] for f in after["context"]["readiness_write_failures"]],
                                  ["earlier", "code-reviewer", "code-tester"])
            self.assertEqual(set(ran_roles), {"code-reviewer", "code-tester"})
            self.assertEqual(set(after["context"]["verification_results"].keys()), {"code-reviewer", "code-tester"})

    def test_specialized_verifiers_run_serially_when_max_parallel_verifiers_is_one(self):
        repo = self.root / "repo-serial"
        base, head = _init_repo(repo)
        db_path = self.root / "state-serial" / "runner.sqlite3"
        cfg = RunnerConfig(state_dir=self.root / "state-serial", db_path=db_path, max_parallel_verifiers=1)
        ran_roles: list[str] = []

        def fake_specialized(_conn, _cfg, _run, local_ctx, spec, **_kwargs):
            role = spec["role"]
            ran_roles.append(role)
            vmap = dict(local_ctx.get("verification_results") or {})
            vmap[role] = {"role": role, "verdict": "pass", "findings": [], "checked_sha": head}
            local_ctx["verification_results"] = vmap
            return [], "done", None

        with closing(store.connect(db_path)) as conn:
            run = store.create_run(
                conn,
                run_id="ser-spec-1",
                plan_id="p",
                task_id="t",
                repo_root=str(repo),
                base_sha=base,
                max_retries=1,
                context={
                    "task_snapshot": {"goal": "g", "write_paths": ["app.py"], "acceptance": ["ok"], "verification": []},
                    "candidates": [{"id": "p1", "executor": "agy", "model": "m1", "effort": "high", "environment": "local", "quota_group": "g1"}],
                    "verification_specs": [
                        {"role": "code-reviewer", "strategy": "code-review-deep", "read_only": True, "resources": [], "required": True},
                        {"role": "code-tester", "strategy": "code-test-isolated", "read_only": False, "resources": [], "required": True},
                    ],
                },
                now=1000,
            )
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture", context=run["context"], current_sha=head, now=1000)

            with patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
                after1 = state_machine._handle_verifying(conn, cfg, run, lambda: 1001)
                self.assertEqual(after1["state"], "VERIFYING")
                self.assertEqual(ran_roles, ["code-reviewer"])
                after2 = state_machine._handle_verifying(conn, cfg, after1, lambda: 1002)
                self.assertEqual(after2["state"], "GATING")
                self.assertEqual(ran_roles, ["code-reviewer", "code-tester"])

    def test_clean_unanimous_pass_skips_synthesizer_but_findings_invokes_it(self):
        repo = self.root / "repo-synth"
        base, head = _init_repo(repo)
        db_path = self.root / "state" / "runner.sqlite3"
        cfg = RunnerConfig(state_dir=self.root / "state", db_path=db_path, max_parallel_verifiers=2)
        cand = {"id": "p1", "executor": "agy", "model": "m1", "effort": "high", "environment": "local", "quota_group": "g1"}
        spec = {"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": False}

        def run_case(run_id: str, f1_findings: list[str], missing=()) -> tuple[list[str], dict]:
            seen_steps: list[str] = []

            def fake_cli(_cfg, _run, step_name, _cand, _prompt, _att, _now):
                seen_steps.append(step_name)
                findings = f1_findings if step_name.endswith(":finder1") else []
                return 1000, 1001, CliResult(
                    status="ok",
                    exit_code=0,
                    session_id=None,
                    structured_output={
                        "role": "code-reviewer",
                        "verdict": "pass",
                        "findings": findings,
                        "checked_sha": head,
                        "evidence": [] if step_name.split(":")[-1] in missing else [f"checked:{step_name}"],
                        "unverified_items": [],
                        "next_action": None,
                    },
                    stdout_log_path="",
                    stderr_log_path="",
                    error_detail=None,
                    retry_after_sec=None,
                )

            with closing(store.connect(db_path)) as conn:
                run = store.create_run(
                    conn,
                    run_id=run_id,
                    plan_id="p",
                    task_id="t",
                    repo_root=str(repo),
                    base_sha=base,
                    max_retries=1,
                    context={"task_snapshot": {"goal": "g", "write_paths": ["app.py"], "acceptance": ["ok"], "verification": []}},
                    now=1000,
                )
                run = store.commit_step(conn, run_id, next_state="PLAN_VALIDATED", reason="f", context=run["context"], current_sha=head, now=1000)
                ctx = dict(run["context"])
                with patch.object(verifiers, "_run_fresh_verifier_cli", side_effect=fake_cli):
                    _, outcome, _ = verifiers._run_code_review_deep(
                        conn, cfg, run, ctx, spec,
                        pick_candidate_fn=lambda _c, _s: cand,
                        next_attempt_fn=store.next_attempt_number,
                        now_fn=lambda: 1000,
                    )
                self.assertEqual(outcome, "done")
                return seen_steps, ctx["verification_results"]["code-reviewer"]

        # Clean pass -> synth skipped
        steps_clean, res_clean = run_case("clean-pass", [])
        self.assertEqual(set(steps_clean), {"verify:code-reviewer:finder1", "verify:code-reviewer:finder2"})
        self.assertEqual(res_clean["verdict"], "pass")
        self.assertTrue(res_clean.get("synthesizer_skipped"))

        # Any finding (even NIT) -> synth still runs
        steps_nit, res_nit = run_case("nit-pass", ["NIT: minor style"])
        self.assertIn("verify:code-reviewer:synth", steps_nit)
        self.assertNotIn("synthesizer_skipped", res_nit)

        for missing in (("finder1",), ("finder1", "finder2")):
            steps, result = run_case("missing-" + str(len(missing)), [], missing)
            self.assertIn("verify:code-reviewer:synth", steps)
            self.assertFalse(result.get("synthesizer_skipped"))

    def test_scope_unittest_discover_commands(self):
        cmd = "PYTHONPATH=src /opt/homebrew/bin/python3 -B -m unittest discover -s test -v"
        self.assertEqual(
            verifiers._scope_unittest_discover_commands(cmd, ["test/test_new.py", "test/test_extra.py"]),
            [
                "PYTHONPATH=src /opt/homebrew/bin/python3 -B -m unittest discover -s test -p test_new.py -v",
                "PYTHONPATH=src /opt/homebrew/bin/python3 -B -m unittest discover -s test -p test_extra.py -v",
            ],
        )
        # Explicit -p filter is left untouched.
        filtered = "PYTHONPATH=src python3 -B -m unittest discover -s test -p test_lazy.py -v"
        self.assertEqual(verifiers._scope_unittest_discover_commands(filtered, ["test/test_new.py"]), [filtered])
        # Unrelated directory is left untouched.
        self.assertEqual(verifiers._scope_unittest_discover_commands(cmd, ["other/test_x.py"]), [cmd])
        # Non-unittest commands are left untouched.
        self.assertEqual(verifiers._scope_unittest_discover_commands("pytest -q", ["test/test_new.py"]), ["pytest -q"])


class NonUtf8PathTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_non_utf8_paths_survive_untracked_and_dirty_mirroring(self):
        # APFS rejects non-UTF-8 filenames, so feed Git's NUL-separated byte
        # stream directly through the real collection/mirroring code paths.
        import os
        from types import SimpleNamespace

        from omb_runner.verifiers import common
        from omb_runner.verifiers.common import _collect_untracked_files, _mirror_dirty_working_tree

        bad_b, good_b = b"bad-\xff.py", b"good.py"
        with patch("subprocess.check_output", return_value=bad_b + b"\0" + good_b + b"\0"):
            collected = _collect_untracked_files(self.root)
        self.assertEqual([os.fsencode(p) for p in collected], [bad_b, good_b])

        repo = self.root / "repo"
        worktree = self.root / "isolated"
        repo.mkdir()
        worktree.mkdir()
        copied = []
        fake = SimpleNamespace(stdout=b" M " + bad_b + b"\0", returncode=0)
        with patch("subprocess.run", return_value=fake), \
             patch("os.path.lexists", return_value=True), \
             patch.object(common, "_copy_isolated_entry",
                          lambda src, dst, *_a: copied.append((src, dst))):
            _mirror_dirty_working_tree(repo, worktree)
        self.assertEqual(len(copied), 1)
        self.assertEqual(os.fsencode(copied[0][0]), os.path.join(os.fsencode(repo), bad_b))

    def test_non_utf8_paths_are_escaped_recoverably_for_json_and_prompts(self):
        import os

        from omb_runner.verifiers.common import escape_path_text, escape_paths

        bad = os.fsdecode(b"bad-\xff.py")
        escaped = escape_paths([bad, "good.py", "한국어.py"])
        blob = json.dumps(escaped, ensure_ascii=False, indent=2).encode("utf-8")
        decoded = json.loads(blob.decode("utf-8"))
        self.assertEqual(decoded, escaped)
        # Original bytes recover exactly from the escaped form.
        recovered = decoded[0].encode("ascii").decode("unicode_escape").encode("latin-1")
        self.assertEqual(recovered, b"bad-\xff.py")
        # Prompt encoding must not fail on the escaped lists.
        prompt = "files: " + json.dumps(escaped, ensure_ascii=False)
        prompt.encode("utf-8")
        self.assertEqual(escape_path_text("한국어.py"), "한국어.py")
        # Literal backslashes are escaped too, so a valid path can never
        # collide with the escaped form of a non-UTF-8 byte path.
        self.assertEqual(escape_path_text("a\\b"), "a\\\\b")
        literal = escape_path_text("bad-\\xff.py")
        self.assertNotEqual(literal, escape_path_text(bad))
        self.assertEqual(
            literal.encode("ascii").decode("unicode_escape").encode("latin-1"),
            b"bad-\\xff.py",
        )

    def test_write_json_atomic_and_report_text_survive_non_utf8_paths(self):
        import os, tempfile
        from pathlib import Path as _Path
        from omb_runner.catalog_schema import escape_id_text, write_json_atomic
        from omb_runner.verifiers.common import escape_nonutf8_text, escape_paths

        bad = os.fsdecode(b"bad-\xff.py")
        with tempfile.TemporaryDirectory() as directory:
            out = _Path(directory) / "input.json"
            payload = {"task_id": f"task:{bad}", "goal": f"edit {bad}", "paths": [bad]}
            write_json_atomic(out, payload)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")), payload)
        self.assertEqual(escape_id_text(f"task:{bad}"), "task:bad-\\xff.py")
        self.assertEqual(escape_paths([bad]), ["bad-\\xff.py"])
        report = f"illegal={bad}\nfindings: {', '.join(escape_paths([bad]))}"
        report_path_text = escape_nonutf8_text(report)
        report_path_text.encode("utf-8")  # human report must be writable as UTF-8
        self.assertNotIn(bad, report_path_text)

    def test_shared_path_escape_and_json_helpers_are_reused(self):
        import os

        from omb_runner import catalog_schema as shared
        from omb_runner import store as runner_store
        from omb_runner.verifiers import common

        self.assertIs(common.escape_path_text, shared.escape_id_text)
        self.assertIs(runner_store.json_text, shared.json_text)
        bad = os.fsdecode(b"bad-\xff.py")
        payload = {"path": bad, "valid": "한국어.py"}
        parsed = json.loads(shared.json_text(payload))
        self.assertEqual(parsed, payload)
        self.assertEqual(shared.json_text(payload).encode("utf-8").decode("utf-8"),
                         shared.json_text(payload))

    def test_gui_handoff_json_survives_non_utf8_repo_root(self):
        import os

        from omb_runner.verifiers import gui

        bad_root = os.fsdecode(b"/tmp/repo-\xff")
        with tempfile.TemporaryDirectory() as directory:
            config = RunnerConfig(state_dir=Path(directory) / "state")
            run = {"run_id": "run-bad", "task_id": "task", "repo_root": bad_root,
                   "current_sha": "a" * 40}
            ctx = {"acceptance_plan_path": None}
            recs, outcome, reason = gui._run_gui_external(
                config, run, ctx, {"role": "gui-review", "resources": []})
            self.assertEqual((recs, outcome), ([], "paused_approval"))
            self.assertEqual(reason, "awaiting_external_gui_verification")
            handoff = config.state_dir / "runs" / "run-bad" / "reports" / "gui-handoff.json"
            loaded = json.loads(handoff.read_text(encoding="utf-8"))
            self.assertEqual(loaded["repo_root"], bad_root)
            self.assertEqual(loaded["acceptance_plan_path"], None)
            # Sibling gui-live handoff path also uses write_json_atomic.
            bad_plan = os.fsdecode(b"/tmp/plan-\xff.json")
            recs2, outcome2, reason2 = gui._run_gui_verify(
                None, config, run,
                {"task_snapshot": {}, "acceptance_plan_path": bad_plan},
                {"role": "gui-live", "strategy": "gui-live", "resources": []},
                pick_candidate_fn=lambda: None,
                next_attempt_fn=lambda _step: 1,
                now_fn=lambda: 1000,
            )
            self.assertEqual((recs2, outcome2), ([], "paused_approval"))
            self.assertEqual(reason2, "awaiting_live_gui_authorization")
            live_handoff = config.state_dir / "runs" / "run-bad" / "reports" / "gui-live-handoff.json"
            loaded_live = json.loads(live_handoff.read_text(encoding="utf-8"))
            self.assertEqual(loaded_live["repo_root"], bad_root)
            self.assertEqual(loaded_live["acceptance_plan_path"], str(Path(bad_plan).resolve()))

    def test_canonical_digest_accepts_non_utf8_git_paths(self):
        import os

        from omb_runner.integrations import canonical_digest

        bad = os.fsdecode(b"bad-\xff.py")
        digest = canonical_digest({"read_paths": [bad]})
        self.assertEqual(len(digest), 64)
        self.assertEqual(digest, canonical_digest({"read_paths": [bad]}))
        self.assertNotEqual(digest, canonical_digest({"read_paths": ["bad-\\xff.py"]}))


if __name__ == "__main__":
    unittest.main()
