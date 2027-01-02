"""Real Git and SQLite; all model traffic is replaced at the CLI boundary."""
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from omb_runner import (
    harness_capture,
    harness_data,
    repo_profile,
    review_capture,
    review_report,
    review_tokens,
    review_worker,
    state_machine,
    store,
    verifiers,
)
from omb_runner.adapters.base import CliResult
from omb_runner.config import RunnerConfig

ROLE = "code-reviewer"
SPEC = {"role": ROLE, "strategy": "code-review-deep", "read_only": True, "resources": [],
        "required": True, "profile": "local", "use_jscpd": False}
FINDINGS = [
    "BLOCKER [bounds]: `service.py:23` references lib/helper.py#L7; private sentinel",
    "SHOULD_FIX: second reference service.py:40",
    "NIT: extra.md:5",
]


class ByteCounter:
    """Make thresholds predictable. No approximation is installed in the runner."""
    @staticmethod
    def encode_ordinary(text):
        return text.encode()


def analyze(request, _timeout):
    with patch.object(review_tokens, "encoding", return_value=ByteCounter()):
        return review_worker.collect(request)


class CaptureTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Tests")
        self.git("config", "user.email", "tests@example.org")
        self.base = self.commit({"outside.py": "# reference\n", "service.py": "old = 1\n",
                                 "retired.txt": "retired\n", "old.py": "value = 3\n"})
        self.head = self.commit({"service.py": "old = 2\n", "lib/helper.py": "def important(): pass\n",
                                 "test/test_service.py": "def test_run(): pass\n", "extra.md": "service.py\n",
                                 "removed.py": "n = 1\n", "retired.txt": None, "old.py": None,
                                 "renamed.py": "value = 3\n"})
        state = self.root / "state"
        self.cfg = RunnerConfig(state_dir=state, db_path=state / "runner.sqlite3", finder_shadow=True,
                                max_parallel_verifiers=2)
        self.conn = self.enterContext(closing(store.connect(self.cfg.db_path)))
        self.calls = []
        self.plans_seen = []
        self.status = {}
        self.findings = FINDINGS
        self.now = 1000
        self.worker = self.enterContext(patch.object(review_capture, "_analyze", side_effect=analyze))
        self.enterContext(patch.object(verifiers, "run_cli", side_effect=self.cli))

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args],
                                       env=repo_profile.clean_git_env(), text=True).strip()

    def commit(self, edits):
        for name, text in edits.items():
            path = self.repo / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(exist_ok=True)
                path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "revision")
        return self.git("rev-parse", "HEAD")

    def cli(self, req, cfg):
        # Observe plan visibility from a different connection and worker thread.
        with closing(harness_data._connect(cfg.db_path, False)) as reader:
            plan = reader.execute("""SELECT s.plan_sha256 FROM shadow_plans s JOIN review_rounds r
                ON r.id=s.round_id WHERE r.run_id=? AND r.role=? AND r.status='pending'""",
                                  (req.run_id, req.step_name[7:].rsplit(":", 1)[0])).fetchone()
            self.plans_seen.append(plan[0] if plan else None)
        self.calls.append(req)
        lens = req.step_name.rsplit(":", 1)[-1]
        status = self.status.get((lens, req.attempt), "ok")
        findings = list(self.findings) if lens == "synth" else []
        out = {"role": ROLE, "checked_sha": self.head, "verdict": "fail" if findings else "pass",
               "findings": findings, "evidence": ["private evidence"], "unverified_items": [], "next_action": None}
        meta = harness_capture.request_metadata(req)
        if req.executor != "agy" and status == "ok":
            meta["usage"] = {"source": "opencode", "reported_steps": 2, "coverage": "full_stream",
                             "input_tokens": 100, "output_tokens": 17, "cached_input_tokens": 5,
                             "cache_write_tokens": 0, "reasoning_tokens": 2, "reported_cost_usd": 0.125}
        return CliResult(status, 0 if status == "ok" else 1, "private-session",
                         out if status == "ok" else None, "", "", None, 10, (meta,))

    def start(self, run_id, *, base=None, specs=None, executor="opencode", **ctx):
        cand = {"id": "local", "executor": executor, "model": "test", "effort": "high",
                "environment": "local", "quota_group": "quota"}
        ctx.update(task_snapshot={"goal": "private goal", "write_paths": ["."], "acceptance": ["ok"],
                                  "verification": []}, candidates=[cand],
                   verification_specs=specs or [{**SPEC, "skip_synth_on_clean_pass": False}])
        run = store.create_run(self.conn, run_id=run_id, plan_id="plan", task_id="task", repo_root=str(self.repo),
                               base_sha=base or self.base, context=ctx, now=self.now)
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
            run = self.advance(run, state)
        return run

    def advance(self, run, state, **kwargs):
        return store.commit_step(self.conn, run["run_id"], next_state=state, context=run["context"],
                                 reason="fixture", current_sha=self.head, now=self.now, **kwargs)

    def verify(self, run):
        self.now += 1
        return state_machine._handle_verifying(self.conn, self.cfg, run, lambda: self.now)

    def latest(self):
        return self.conn.execute("SELECT * FROM review_rounds ORDER BY id DESC LIMIT 1").fetchone()

    def rows(self, sql, *args):
        return [tuple(r) for r in self.conn.execute(sql, args)]

    def test_review_changes_fit_metadata_limit_even_for_larger_patch(self):
        head = self.commit({"service.py": "old = 2\n" + "# long line\n" * 1024})
        snapshot = review_worker.Snapshot(self.repo)
        with patch.object(review_worker, "MAX_BYTES", 4096):
            changes = snapshot.changes(self.base, head)
        self.assertEqual(changes["service.py"]["change"], "M")
        self.assertEqual(changes["renamed.py"]["rename_peer"], "old.py")

    def test_review_patch_reproduces_with_global_no_prefix(self):
        config = self.root / "review.gitconfig"
        config.write_text("[diff]\n    noprefix = true\n    context = 1\n    mnemonicPrefix = true\n")
        def analyze_without_global(request, timeout):
            # Match the environment of the isolated observer process.
            with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull}):
                return analyze(request, timeout)
        self.worker.side_effect = analyze_without_global
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            self.verify(self.start("no-prefix"))
        self.assertEqual(self.latest()["snapshot_matched"], 1)

    def test_complete_input_precedes_calls_and_original_findings_survive_truncated_attempt(self):
        self.findings = [*FINDINGS, FINDINGS[0], "BLOCKER: " + "x" * 70000 + " lib/helper.py:999"]
        end = self.verify(self.start("complete"))
        self.assertEqual(end["state"], "GATING")
        self.assertEqual(end["context"]["verification_results"][ROLE]["verdict"], "fail")
        row = self.latest()
        self.assertEqual((row["status"], row["snapshot_matched"], row["measurement_error"]), ("complete", 1, None))
        self.assertEqual((row["head_sha"], row["base_sha"]), (self.head, self.base))
        self.assertEqual(self.rows("SELECT status,reason FROM shadow_plans"), [("baseline", "no_verified_predecessor")])
        self.assertEqual(self.plans_seen, [self.rows("SELECT plan_sha256 FROM shadow_plans")[0][0]] * 3)
        self.assertEqual(self.rows("SELECT COUNT(*),MIN(mandatory) FROM review_files"), [(8, 1)])
        self.assertEqual(self.rows("""SELECT path,change,rename_peer FROM review_files
            WHERE rename_peer IS NOT NULL ORDER BY path"""),
                         [("old.py", "D", "renamed.py"), ("renamed.py", "A", "old.py")])
        self.assertEqual(self.rows("SELECT change,candidate_oid FROM review_files WHERE path='retired.txt'"),
                         [("D", None)])
        self.assertEqual(self.rows("SELECT role,number,input_tokens FROM review_attempts ORDER BY attempt_id"),
                         [("finder1", 1, 100), ("finder2", 1, 100), ("synth", 1, 100)])
        raw = self.rows("SELECT result_json FROM step_attempts WHERE id=?", row["final_attempt_id"])[0][0]
        self.assertTrue(json.loads(raw)["truncated"])
        self.assertEqual(self.rows("SELECT ordinal,duplicate_of FROM finding_observations ORDER BY ordinal"),
                         [(0, None), (1, None), (2, None), (3, 0), (4, None)])
        self.assertEqual(self.rows("""SELECT path,line,representative FROM finding_locations
            WHERE finding_ordinal IN (0,4) ORDER BY finding_ordinal,ordinal"""),
                         [("service.py", 23, 1), ("lib/helper.py", 7, 0), ("lib/helper.py", 999, 1)])
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])
        for key in ("patch", "paths"):
            path = self.cfg.state_dir / "runs" / "complete" / "logs" / row[key + "_name"]
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), row[key + "_sha256"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        public = json.dumps(list(harness_data.events(self.conn)))
        for private in ("service.py", "private", "shadow", "review_identity", "plan_sha256", str(self.root)):
            self.assertNotIn(private, public)
        self.assertEqual(len(list(harness_data.events(self.conn))), 6)

    def test_parallel_deep_roles_project_once_after_checkpoint(self):
        main = threading.get_ident()

        def coordinator(request, timeout):
            self.assertEqual(threading.get_ident(), main)
            self.assertFalse(self.calls)
            return analyze(request, timeout)

        self.worker.side_effect = coordinator
        roles = [ROLE, "second-reviewer"]
        specs = [{**SPEC, "role": role, "skip_synth_on_clean_pass": False} for role in roles]
        with patch.object(review_capture, "record_step", wraps=review_capture.record_step) as record:
            run = self.start("parallel", specs=specs)
            end = self.verify(run)
            call = record.call_args
        self.assertEqual(end["state"], "GATING")
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(len(set(self.plans_seen)), 2)
        self.assertNotIn(None, self.plans_seen)
        self.assertEqual(self.rows("SELECT role,status FROM review_rounds ORDER BY id"),
                         [(role, "complete") for role in roles])
        review_capture.record_step(*call.args)
        self.assertEqual(self.rows("SELECT COUNT(*),COUNT(DISTINCT completion_seq) FROM review_rounds"), [(2, 1)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM review_attempts"), [(6,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM finding_observations"), [(6,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM review_capture_failures"), [(0,)])

    def test_previous_synth_only_history_reverts_and_scoring(self):
        self.verify(self.start("one"))
        first = self.latest()
        self.head = self.commit({"test/test_service.py": "def test_other(): pass\n", "removed.py": None})
        self.findings = [FINDINGS[0], FINDINGS[0], "BLOCKER: outside.py:19", "SHOULD_FIX: unknown",
                         "SHOULD_FIX: test_service.py:1 and outside.py:10"]
        self.verify(self.start("two"))
        second = self.latest()
        self.assertEqual(second["previous_id"], first["id"])
        self.assertEqual(self.rows("SELECT path FROM review_files WHERE round_id=? AND mandatory=1 ORDER BY path",
                                   second["id"]), [("removed.py",), ("test/test_service.py",)])
        delta = self.rows("""SELECT cumulative,delta_change,delta_tokens,patch_tokens FROM review_files
                             WHERE round_id=? AND path='removed.py'""", second["id"])[0]
        self.assertEqual((delta[0], delta[1], delta[3]), (0, "D", None))
        self.assertGreater(delta[2], 0)
        self.assertEqual(self.rows("SELECT path,history FROM shadow_scores WHERE history>0 ORDER BY path"),
                         [("lib/helper.py", 1), ("service.py", 1)])
        self.assertEqual(self.rows("SELECT COUNT(rank) FROM shadow_scores"), [(6,)])
        self.assertGreater(self.rows("SELECT ppr FROM shadow_scores WHERE path='service.py'")[0][0], 0)
        expected = self.rows("SELECT plan_sha256 FROM shadow_plans WHERE round_id=?", second["id"])[0][0]
        self.assertEqual(self.plans_seen[-3:], [expected] * 3)
        summary = review_report.report(self.conn)
        comparison = summary["comparison"]
        self.assertEqual((comparison["anchors"], comparison["blockers"], comparison["multi"]), (2, 1, 1))
        self.assertEqual(summary["selection_notes"],
                         {"unresolved": 1, "duplicates": 1, "external_anchor": 1, "also_external": 1})
        for order in ("manifest", "history", "ppr"):
            obs = comparison["orders"][order]
            self.assertEqual(obs["residual_anchors"], 1)
            self.assertIsNotNone(obs["residual_auc"])
            self.assertEqual(sorted(obs["budgets"]), [25, 50, 75, 90])
            for value in obs["budgets"].values():
                self.assertGreaterEqual(value["anchors"], 1)
                self.assertLessEqual(value["patch_tokens"], comparison["full_patch_tokens"])
        self.findings = ["SHOULD_FIX: extra.md:1"]
        self.verify(self.start("repeated"))
        self.assertEqual(self.plans_seen[-3:], [expected] * 3)
        self.assertEqual(review_report.report(self.conn)["comparison"], comparison)
        self.head = self.commit({"test/test_service.py": "def test_three(): pass\n"})
        self.verify(self.start("three"))
        self.assertEqual(self.latest()["previous_id"], second["id"])
        self.assertEqual(self.rows("""SELECT path,history FROM shadow_scores WHERE round_id=?
                            AND path IN ('service.py','extra.md') ORDER BY path""", self.latest()["id"]),
                         [("extra.md", 0.0), ("service.py", 1.65)])

    def test_skipped_synthesis_does_not_consume_the_first_completed_comparison(self):
        self.verify(self.start("initial"))
        self.head = self.commit({"service.py": "value = 2\n"})
        self.findings = []
        self.verify(self.start("fast", specs=[SPEC]))
        self.assertEqual(self.latest()["status"], "synth_skipped")
        self.findings = ["SHOULD_FIX service.py:1 missed guard"]
        self.verify(self.start("full"))
        report = review_report.report(self.conn, run_id="full")
        self.assertIn("comparison", report["rounds"][0])
        self.assertEqual(report["comparison"]["anchors"], 1)
        self.verify(self.start("repeat"))
        total = review_report.report(self.conn)
        self.assertEqual(total["comparison"], report["comparison"])
        self.assertEqual(total["selection_notes"]["repeated_heads"], 1)

    def test_disabled_capture_shadow_and_storage_errors_do_not_change_verification(self):
        db = self.cfg.db_path
        controls = []
        for n, (capture, shadow, failure) in enumerate([
            (False, True, None), (True, False, None), (True, True, None), (True, True, "prepare"),
            (True, True, "attempts"), (True, True, "analysis_timeout"),
        ]):
            self.now = 1000
            self.calls.clear()
            self.plans_seen.clear()
            self.cfg = replace(self.cfg, review_capture=capture, finder_shadow=shadow, db_path=db.with_name(f"{n}.db"))
            self.conn = self.enterContext(closing(store.connect(self.cfg.db_path)))
            self.worker.reset_mock()
            if failure in ("prepare", "attempts"):
                table = "review_rounds" if failure == "prepare" else "review_attempts"
                self.conn.execute(f"""CREATE TRIGGER storage_failure BEFORE INSERT ON {table}
                                      BEGIN SELECT RAISE(FAIL,'simulated storage failure'); END""")
            if failure == "analysis_timeout":
                self.worker.side_effect = lambda *_: {"error": "analysis_timeout"}
            end = self.verify(self.start("same-id"))
            self.assertEqual(end["state"], "GATING")
            self.assertEqual(len(self.calls), 3)
            self.assertEqual(self.worker.call_count, int(capture))
            controls.append((sorted(self.calls, key=lambda r: r.step_name), end["context"],
                             store.list_transition_events(self.conn, "same-id")))
            self.assertEqual(controls[0], controls[-1])
            self.assertEqual(self.rows("SELECT COUNT(*) FROM shadow_plans"),
                             [(int(capture and shadow and failure != "prepare"),)])
            self.assertEqual(self.rows("SELECT COUNT(*) FROM step_attempts"), [(3,)])
            report = review_report.report(self.conn)
            self.assertEqual(report["usage"]["measures"]["reported_cost_usd"]["total"], 0.375)
            self.assertEqual(report["projection_failures"], int(failure in ("prepare", "attempts")))
            if failure in ("prepare", "attempts") or not capture:
                self.assertEqual(report["unlinked_deep_attempts"], 3)
            if failure == "analysis_timeout":
                self.assertEqual(report["plans"], {"unmeasured": 1})
                self.assertEqual(report["measurement_errors"], {failure: 1})

    def test_quota_pause_resume_only_missing_lens_and_synth(self):
        self.status = {("finder1", 1): "quota_429", ("synth", 1): "quota_429"}
        run = self.verify(self.start("quota"))
        self.assertEqual(run["state"], "VERIFYING")
        for _ in range(2):
            paused = self.verify(run)
            self.assertEqual(paused["state"], "PAUSED_QUOTA")
            self.assertEqual(self.latest()["status"], "pending")
            self.now = paused["resume_after"]
            run = self.verify(self.advance(paused, "VERIFYING"))
        self.assertEqual(run["state"], "GATING")
        self.assertEqual(len(set(self.plans_seen)), 1)
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.rows("SELECT status FROM review_rounds"), [("complete",)])
        self.assertEqual(self.rows("SELECT role,number FROM review_attempts ORDER BY attempt_id"),
                         [("finder1", 1), ("finder2", 1), ("finder1", 2), ("synth", 1), ("synth", 2)])
        usage = review_report.report(self.conn)["usage"]
        self.assertEqual((usage["repeat_attempts"], usage["attempts"]), (2, 5))
        self.assertEqual(usage["measures"]["input_tokens"],
                         {"reported": 300, "total": None, "missing_requests": 2, "missing_fraction": 0.4})

    def test_ranked_plan_does_not_change_requests_across_split_synthesis(self):
        parent = self.head
        child = self.commit({"test/test_service.py": "def test_more(): pass\n"})
        results = []
        for n, shadow in enumerate((False, True)):
            self.now = 1000
            self.cfg = replace(self.cfg, finder_shadow=shadow, db_path=self.cfg.db_path.with_name(f"{n}.db"))
            self.conn = self.enterContext(closing(store.connect(self.cfg.db_path)))
            self.git("checkout", "-q", "--detach", parent)
            self.head = parent
            self.verify(self.start("parent"))
            self.git("checkout", "-q", "--detach", child)
            self.head = child
            self.calls.clear()
            self.plans_seen.clear()
            spec = {**SPEC, "skip_synth_on_clean_pass": False,
                    "selection": {"required_tools": ["repository", "shell"], "allowed_tiers": [3]}}
            run = self.start("child", specs=[spec])
            candidates = {"candidates": run["context"]["candidates"]}
            with patch.object(state_machine.integrations, "verifier_candidates", return_value=(0, candidates, "")):
                pending = self.verify(run)
                self.assertEqual(pending["state"], "VERIFYING")
                self.assertEqual(self.latest()["status"], "pending")
                self.assertEqual(len(self.calls), 2)
                end = self.verify(pending)
            self.assertEqual(self.latest()["status"], "complete")
            self.assertEqual(end["state"], "GATING")
            self.assertEqual(len(self.calls), 3)
            self.assertEqual(len(set(self.plans_seen)), 1)
            self.assertEqual(bool(self.plans_seen[-1]), shadow)
            self.assertEqual(self.rows("SELECT COUNT(*) FROM shadow_scores")[0][0] > 0, shadow)
            results.append((sorted(self.calls, key=lambda r: r.step_name), end["context"],
                            store.list_transition_events(self.conn, "child")))
        self.assertEqual(results[0], results[1])

    def test_return_to_superseded_input_keeps_the_plan_and_first_accepted_label(self):
        original = self.head
        self.status = {("synth", 1): "quota_429", ("synth", 2): "quota_429"}
        run = self.verify(self.start("return"))
        first = self.latest()["id"]
        self.head = self.commit({"service.py": "old = 55\n"})
        self.now = run["context"]["quota_resets"][0] + 1
        run = self.verify(self.advance(run, "VERIFYING"))
        self.assertEqual(self.rows("SELECT status FROM review_rounds ORDER BY id"), [("superseded",), ("pending",)])
        self.git("checkout", "-q", "--detach", original)
        self.head = original
        self.now = max(run["context"]["quota_resets"]) + 1
        end = self.verify(self.advance(run, "VERIFYING"))
        self.assertEqual(end["state"], "GATING")
        self.assertEqual(self.rows("SELECT status FROM review_rounds ORDER BY id"), [("complete",), ("superseded",)])
        self.assertEqual(self.plans_seen[0], self.plans_seen[-1])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM review_attempts WHERE round_id=?", first), [(6,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shadow_plans"), [(2,)])

    def test_unlinked_attempt_without_a_model_stays_in_the_denominator(self):
        run = self.start("legacy")
        attempt = store.AttemptRecord(step_name="verify:code-reviewer:finder1", attempt=1,
                                      status="nonzero_exit", started_at=1, finished_at=2)
        self.advance(run, "FAILED", attempt_record=attempt)
        report = review_report.report(self.conn)
        self.assertEqual(report["unlinked_deep_attempts"], 1)
        self.assertEqual(report["usage"]["attempts_without_requests_fraction"], 1)
        self.assertIsNone(report["by_role"]["finder1"]["measures"]["input_tokens"]["total"])

    def test_document_synthesis_does_not_count_as_a_deep_review(self):
        doc = store.AttemptRecord(step_name="verify:docs-auditor:egm:synth", attempt=1, model="test",
                                  status="ok", started_at=1, finished_at=2)
        self.advance(self.start("docs"), "GATING", attempt_record=doc)
        self.assertEqual(review_report.report(self.conn)["runs"], 0)
        mixed = self.advance(self.start("mixed"), "VERIFYING", attempt_record=doc)
        self.verify(mixed)
        report = review_report.report(self.conn)
        self.assertEqual(report["runs"], 1)
        self.assertEqual(report["unlinked_deep_attempts"], 0)
        self.assertEqual(report["usage"]["attempts"], 4)
        self.assertEqual(report["by_role"]["synth"]["attempts"], 1)
        self.assertEqual(report["by_role"]["other_verifier"]["attempts"], 1)

    def test_interrupted_skipped_unverified_and_dirty_snapshots(self):
        self.status = {("finder2", 1): "quota_429"}
        partial = self.verify(self.start("cancel"))
        self.advance(partial, "CANCELLED")
        self.assertEqual(self.latest()["status"], "interrupted")
        self.status = {("finder1", 1): "timed_out"}
        self.verify(self.start("failed-finder"))
        self.assertEqual(self.latest()["status"], "unverified")
        self.status.clear()
        self.verify(self.start("clean", specs=[SPEC]))
        self.assertEqual((self.latest()["status"], self.latest()["previous_id"]), ("synth_skipped", None))
        self.assertEqual(len(self.calls), 6)
        (self.repo / "untracked.txt").write_text("local edits")
        self.verify(self.start("dirty"))
        self.assertEqual((self.latest()["snapshot_matched"], self.latest()["measurement_error"]),
                         (0, "dirty_checkout"))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shadow_scores"), [(0,)])

    def test_new_input_replaces_pending_round_but_retains_both_snapshots(self):
        self.status = {("synth", 1): "quota_429"}
        run = self.verify(self.start("new-input"))
        self.assertEqual(self.latest()["status"], "pending")
        self.head = self.commit({"renamed.py": "# updated\n"})
        self.now += 20
        run = self.advance(run, "VERIFYING")
        self.assertEqual(self.verify(run)["state"], "GATING")
        self.assertEqual(self.rows("SELECT status,previous_id FROM review_rounds ORDER BY id"),
                         [("superseded", None), ("complete", None)])
        self.assertEqual(len(self.calls), 6)
        logs = self.cfg.state_dir / "runs" / "new-input" / "logs"
        self.assertEqual(len(list(logs.glob("code-review-diff-*.patch"))), 2)
        self.assertEqual(len(list(logs.glob("changed-files-*.json"))), 1)

    def test_effective_base_and_verified_pr_head_lineage_across_merge_candidates(self):
        def review_merge(name, number):
            head = self.head
            self.head = self.git("commit-tree", "HEAD^{tree}", "-p", self.base, "-p", head, "-m", name)
            self.git("checkout", "-q", "--detach", self.head)
            merge = {"base_sha": self.base, "head_sha": head, "candidate_sha": self.head, "policy_sha256": "1" * 64,
                     "merge_findings_version": state_machine.MERGE_FINDINGS_VERSION}
            changed = self.git("diff", "--no-renames", "--name-only", self.base, self.head, "--").splitlines()
            plan = {"stage": "merge", "changed_paths": sorted(changed)}
            self.verify(self.start(name, merge_candidate=merge, verification_plan=plan,
                                   deliver_repository="owner/repo", deliver_pr=number))
            self.assertEqual(self.latest()["head_sha"], head)
            self.assertEqual(self.latest()["candidate_sha"], self.head)
            self.assertEqual(self.latest()["snapshot_matched"], 1)
            self.git("checkout", "-q", "--detach", head)
            self.head = head

        # A merge review hashes Git's binary patch, not the textual "files differ" marker.
        self.head = self.commit({"sample.bin": "\x00snapshot\n"})
        review_merge("initial", 7)
        first = self.latest()["id"]
        older_head = self.head
        self.head = self.commit({"renamed.py": "value = 4\n"})
        review_merge("different-pr", 11)
        self.assertIsNone(self.latest()["previous_id"])
        review_merge("next", 7)
        self.assertEqual(self.latest()["previous_id"], first)
        self.verify(self.start("branch", base=older_head, review_base_ref=self.base))
        self.assertEqual(self.latest()["base_sha"], self.base)
        self.assertIsNone(self.latest()["previous_id"])
        self.head = self.commit({"service.py": "old = 4\n"})
        self.verify(self.start("new-base", base=older_head))
        self.assertEqual(self.latest()["base_sha"], older_head)
        self.assertIsNone(self.latest()["previous_id"])

    def test_agy_quota_log_contributes_only_to_reported_usage_across_resume(self):
        def measured(req, cfg):
            result = self.cli(req, cfg)
            path = self.root / f"{req.step_name}-{req.attempt}.log"
            path.write_text(json.dumps({
                "status": "SUCCESS" if result.status == "ok" else "ERROR", "conversation_id": "private",
                "response": "private", "num_turns": 2, "usage": {"input_tokens": 7, "output_tokens": 2,
                "cache_read_tokens": 21, "thinking_tokens": 1, "total_tokens": 9},
            }))
            harness_capture.observe_usage(result.request_metadata[0], req.executor, path,
                                          interrupted=result.exit_code != 0)
            return result

        self.status = {("synth", 1): "quota_429"}
        with patch.object(verifiers, "run_cli", side_effect=measured):
            run = self.verify(self.start("metered", executor="agy"))
            paused = self.verify(run)
            self.assertEqual(paused["state"], "PAUSED_QUOTA")
            self.now = paused["resume_after"]
            self.assertEqual(self.verify(self.advance(paused, "VERIFYING"))["state"], "GATING")
        self.assertEqual(self.rows("""SELECT usage_source,coverage,input_tokens,reported_cost_usd
                                     FROM review_attempts WHERE status='quota_429'"""),
                         [("agy", "partial_stream", 7, None)])
        usage = review_report.report(self.conn)["by_executor"]["agy"]
        self.assertEqual(usage["coverage"], {"partial_stream": 1, "full_stream": 3})
        self.assertEqual(usage["measures"]["input_tokens"]["reported"], 28)
        self.assertIsNone(usage["measures"]["input_tokens"]["total"])
        self.assertEqual(usage["measures"]["cached_input_tokens"]["reported"], 84)
        self.assertEqual(usage["measures"]["reported_cost_usd"]["missing_fraction"], 1)
        self.assertIsNone(usage["measures"]["reported_cost_usd"]["reported"])

    def test_cli_usage_includes_unmetered_execution_repairs_failures_and_partial_streams(self):
        end = self.verify(self.start("usage", executor="agy"))
        fixing = self.advance(end, "FIX_LOOP")
        worker = self.advance(fixing, "EXECUTING", retry_count=1)
        partial = {"prompt_sha256": "a" * 64, "prompt_bytes": 23, "usage": {
            "source": "codex", "reported_steps": 1, "input_tokens": 42, "coverage": "partial_stream"}}
        attempt = store.AttemptRecord(step_name="exec", attempt=1, status="nonzero_exit", model="m",
                                      executor="codex", started_at=1, finished_at=2, request_metadata=(partial,))
        worker = self.advance(worker, "EXECUTING", attempt_record=attempt)
        self.advance(worker, "FAILED", attempt_record=replace(attempt, attempt=2, request_metadata=()))
        out = io.StringIO()
        with redirect_stdout(out):
            code = harness_data.main(["--db", str(self.cfg.db_path), "reviews", "--run-id", "usage"])
        self.assertEqual(code, 0)
        self.assertNotIn("private", out.getvalue())
        self.assertNotIn("service.py", out.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report["usage"]["attempts"], 5)
        self.assertEqual(report["usage"]["attempts_without_requests"], 1)
        self.assertEqual(report["by_role"]["repair"]["status"], {"nonzero_exit": 2})
        self.assertEqual(report["by_executor"]["agy"]["coverage"], {"missing": 3})
        self.assertEqual(report["by_executor"]["codex"]["coverage"], {"partial_stream": 1})
        self.assertIsNone(report["usage"]["measures"]["reported_cost_usd"]["reported"])
        self.assertEqual(report["usage"]["measures"]["input_tokens"]["reported"], 42)
        self.assertIsNone(report["usage"]["measures"]["input_tokens"]["total"])

    def test_real_offline_subprocess_missing_tokenizer_and_timeout(self):
        self.worker.side_effect = None
        self.worker.return_value = {"error": "test"}
        self.verify(self.start("probe"))
        request = self.worker.call_args.args[0]
        with patch.object(review_capture, "_analyze", ORIGINAL_WORKER):
            result = review_capture._analyze({**request, "cache": str(self.root / "missing")}, 15)
            self.assertTrue(result["matched"])
            self.assertIn(result["error"], ("tokenizer_unavailable", "tokenizer_cache_unavailable",
                                            "tokenizer_version_or_hash"))
            self.assertEqual(review_capture._analyze(request, 0), {"error": "analysis_timeout"})

    def test_review_worker_ipc_request_survives_mixed_editable_versions(self):
        self.verify(self.start("ipc-first"))
        self.head = self.commit({"removed.py": "n = 2\n"})
        self.verify(self.start("ipc"))
        request = self.worker.call_args.args[0]
        # A coordinator left in memory during a package update still sends the
        # legacy key, and a worker from before an update only reads that key.
        self.assertTrue(request["shadow"])
        self.assertNotIn("finder_shadow", request)
        self.assertTrue(request["prior"])
        legacy = {k: v for k, v in request.items() if k not in ("shadow", "finder_shadow")}
        legacy["shadow"] = request["shadow"]
        result = analyze(legacy, 15)
        self.assertTrue(result.get("matched"))
        self.assertNotIn("error", result)
        self.assertIn("graph_sha256", result)
        self.assertTrue(result["walk"])
        with self.assertRaises(KeyError):
            analyze({k: v for k, v in legacy.items() if k != "shadow"}, 15)

    def test_unavailable_history_starts_full_baseline_and_wrong_merge_not_linked(self):
        self.verify(self.start("snapshot"))
        request = self.worker.call_args.args[0]
        res = analyze({**request, "prior": [(11, "0" * 40)]}, 15)
        self.assertIsNone(res["previous_id"])
        self.assertTrue(all(f["mandatory"] for f in res["files"].values()))
        with self.assertRaisesRegex(ValueError, "invalid_merge_lineage"):
            analyze({**request, "merge": True}, 15)
        self.assertEqual(analyze({**request, "diff_sha256": "wrong"}, 15)["error"], "snapshot_mismatch")

    def test_read_only_report_does_not_migrate_and_reopening_keeps_original_data(self):
        old = self.root / "legacy" / "old.db"
        old.parent.mkdir()
        with closing(sqlite3.connect(old)) as legacy:
            legacy.executescript(store.SCHEMA_SQL)
            legacy.execute("""INSERT INTO runs(run_id,plan_id,task_id,repo_root,base_sha,state,created_at,
                              updated_at,context_json) VALUES ('test','p','task',?,?,'DONE',1,2,'{}')""",
                           (str(self.repo), self.base))
            legacy.commit()
        image = old.read_bytes()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(harness_data.main(["--db", str(old), "reviews"]), 2)
        self.assertEqual(old.read_bytes(), image)
        for _ in range(2):
            with closing(store.connect(old)) as migrated:
                self.assertEqual(store.load_run(migrated, "test")["base_sha"], self.base)
                self.assertEqual(review_report.report(migrated)["runs"], 0)
                self.assertEqual(migrated.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_default_observe_without_shadow_and_independent_kill_switch(self):
        self.assertFalse(RunnerConfig().finder_shadow)
        self.assertTrue(RunnerConfig().review_capture)
        with patch.dict(os.environ, OMB_FINDER_SHADOW="yes", OMB_REVIEW_CAPTURE="0"):
            cfg = RunnerConfig.from_env(state_dir=self.root)
            self.assertFalse(cfg.review_capture)
            self.assertTrue(cfg.finder_shadow)


ORIGINAL_WORKER = review_capture._analyze
