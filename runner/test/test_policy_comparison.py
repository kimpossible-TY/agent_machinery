"""End-to-end comparison import with local commits, fixture transcripts and simulated reviews."""
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import time
from unittest.mock import patch

from omb_runner import config as runner_config, integrations, merge_comparison, state_machine, store, verifiers
from runner_test_case import IsolatedRunnerTestCase
import test_merge_policy_gate as fixtures


def digest(text):
    return sha256(text.encode()).hexdigest()


PASS = "test_one (Example.test_one) ... ok\n\nRan 1 test in 0.4s\n\nOK\n"
FAIL = ("test_two (Example.test_two) ... FAIL\nFAIL: test_two (Example.test_two)\n"
        "AssertionError: 1 != 0\n\nRan 1 test in 0.2s\n\nFAILED (failures=1)\n")
IMAGE = "python@sha256:" + "2" * 64


class Comparison(IsolatedRunnerTestCase):
    def setUp(self):
        h = self.hub = fixtures.MergePolicyGateTest()
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.git("switch", "-q", "-c", "reference")
        reference = h.commit("src/feature.py", "n = 1")
        h.git("switch", "-q", "candidate")
        script = "runner/check.py"
        h.commit(script, "raise ValueError('not for direct execution')")
        commands = [f"docker run {IMAGE} unit", f"docker run {IMAGE} {script}"]
        profile = h.profile()
        profile["verification_policy"]["stages"]["merge"]["test_commands"] = commands
        self.head = h.commit(".omb-runner.json", json.dumps(profile))
        combined = h.git("merge-tree", "--write-tree", self.head, reference)
        h.git("switch", "-q", "main")
        h.git("merge", "-q", "--no-ff", "--no-edit", self.head)
        self.sha = h.git("rev-parse", "HEAD")
        contract = dict(version=1, base_sha=h.base_sha, reference_sha=reference, image=IMAGE, script=script,
                        script_sha256=digest((h.repo/script).read_text()), controls=[], review_topics=["stale logs"])
        self.packet = dict(contract=contract, head_sha=self.head, combined_tree=combined,
                           profile_sha256=digest(json.dumps(profile)), results=[])
        for index, (command, log) in enumerate(zip(commands, [PASS, FAIL])):
            pinned = log.replace("0.4s", "0s").replace("0.2s", "0s")
            contract["controls"].append(dict(name=("positive","negative")[index], tests=1, failures=index,
                                              command_sha256=digest(command), transcript_sha256=digest(pinned)))
            self.packet["results"].append(dict(log=log, log_sha256=digest(log), exit_code=index,
                                               command_sha256=digest(command), timed_out=False))
        directory = h.state.parent.resolve() / "controls"
        directory.mkdir(mode=0o700)
        self.path = directory / (self.head + ".json")
        self.write(self.packet)
        self.selection = {str(h.repo.resolve()): dict(directory=str(directory),
                                                    contract_sha256=integrations.canonical_digest(contract))}
        self.enterContext(patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(self.selection)}))

    def write(self, packet):
        self.path.write_text(json.dumps(packet))
        self.path.chmod(0o600)

    def preview(self):
        return self.hub.merge_review(self.sha, "--preview-policy")

    def test_separate_context_reaches_all_three_reviews_and_keeps_base_checks(self):
        code, preview = self.preview()
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["verification_plan"]["test_commands"], [self.hub.test_command])
        self.assertFalse(self.hub.test_marker.exists())
        with patch.object(verifiers, "_run_fresh_verifier_cli", wraps=verifiers._run_fresh_verifier_cli) as cli:
            code, result = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0)
        self.assertEqual(len(cli.call_args_list), 3)
        for call in cli.call_args_list:
            prompt = call.args[4]
            self.assertIn(self.packet["contract"]["reference_sha"], prompt)
            self.assertIn(self.packet["combined_tree"], prompt)
            self.assertIn("예상한 단언 실패 1건", prompt)
            self.assertIn("stale logs", prompt)
        self.assertEqual(result["merge_candidate"], preview["merge_candidate"])
        checks = result["gate_summary"]["checks"]
        self.assertEqual([r["command"] for r in checks["verification"]], [self.hub.test_command])
        summary = checks["merge_comparison"]
        self.assertEqual(integrations.canonical_digest(summary), preview["merge_candidate"]["comparison_sha256"])
        self.assertEqual(summary["candidate_sha"], self.sha)
        self.assertEqual(summary["head_sha"], self.head)
        self.assertEqual([c["exit_code"] for c in summary["controls"]], [0,1])
        self.assertEqual([c["purpose"] for c in summary["controls"]], ["unittest", "script"])
        self.assertNotIn("AssertionError", json.dumps(summary))
        self.assertEqual(self.hub.git("status","--porcelain"), "")
        self.assertEqual(self.hub.runner("resume", "--run-id", result["run_id"])[1]["state"],"DONE")
        modified = deepcopy(self.packet)
        row = modified["results"][0]
        row["log"] = PASS.replace("0.4s", "0.9s")
        row["log_sha256"] = digest(row["log"])
        self.write(modified)
        self.assertNotEqual(self.preview()[1]["merge_candidate"], preview["merge_candidate"])
        resumed = self.hub.runner("resume", "--run-id", result["run_id"])
        self.assertEqual(resumed[1].get("error"), "stale_merge_comparison")
        self.path.unlink()
        for code, rejected in (self.hub.runner("resume", "--run-id", result["run_id"]), self.preview()):
            self.assertEqual((code,rejected.get("error")), (2,"invalid_merge_comparison"))

    def test_binding_does_not_affect_another_checkout_or_reuse_unbound_run(self):
        with patch.dict(os.environ, {merge_comparison.VARIABLE: '{"other": {}}'}):
            code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0)
        self.assertNotIn("comparison_sha256", first["merge_candidate"])
        code, next_run = self.hub.run_deep_review(self.sha)
        self.assertEqual(code,0)
        self.assertNotEqual(first["run_id"], next_run["run_id"])

    def test_wrong_inputs_missing_results_and_changed_expectations_are_not_evidence(self):
        for key, value in (("head_sha",self.sha),("combined_tree","0"*40),("profile_sha256","0"*64),
                           ("results",[]),("contract",dict(self.packet["contract"], reference_sha=self.sha))):
            with self.subTest(key=key):
                self.write(dict(self.packet, **{key:value}))
                self.assertEqual(self.preview()[1].get("error"), "invalid_merge_comparison")
        for key, value in (("timed_out",True),("exit_code",2),("exit_code",True),("log_sha256","0"*64),
                           ("command_sha256","1"*64),("log",FAIL.replace("1 != 0","2 != 0"))):
            with self.subTest(key=key):
                changed = deepcopy(self.packet)
                row = changed["results"][1]
                row[key] = value
                if key == "log":
                    row["log_sha256"] = digest(value)
                self.write(changed)
                self.assertEqual(self.preview()[1].get("error"), "invalid_merge_comparison")
        self.assertFalse(self.hub.test_marker.exists())
        self.write(self.packet)
        self.path.chmod(0o644)
        self.assertEqual(self.preview()[1].get("error"), "invalid_merge_comparison")

    def test_even_pinned_errors_skips_or_unselected_commands_cannot_qualify(self):
        for log in (FAIL.replace("failures=1","errors=1"), PASS.replace("OK","OK (skipped=1)"), "startup error"):
            packet = deepcopy(self.packet)
            packet["results"][1].update(log=log,log_sha256=digest(log))
            packet["contract"]["controls"][1]["transcript_sha256"] = digest(
                log.replace("0.2s","0s").replace("0.4s","0s"))
            self.reject_pinned(packet)
        for field,value in (("base_sha",self.head),("script_sha256","a"*64),("image","other@sha256:"+"4"*64)):
            packet = deepcopy(self.packet)
            packet["contract"][field] = value
            self.reject_pinned(packet)
        packet = deepcopy(self.packet)
        for row in (packet["results"][0],packet["contract"]["controls"][0]):
            row["command_sha256"] = "8"*64
        self.reject_pinned(packet)

    def test_reference_cannot_replace_policy_or_pinned_test_script(self):
        h = self.hub
        for i, path in enumerate(("runner/check.py", ".omb-runner.json")):
            with self.subTest(path=path):
                h.git("switch", "-q", "-c", f"modified-{i}", self.head)
                reference = h.commit(path, "{}")
                h.git("switch", "-q", "main")
                packet = deepcopy(self.packet)
                packet["contract"]["reference_sha"] = reference
                packet["combined_tree"] = h.git("merge-tree", "--write-tree", self.head, reference)
                self.reject_pinned(packet)

    def reject_pinned(self, packet):
        self.write(packet)
        selection = deepcopy(self.selection)
        selection[str(self.hub.repo.resolve())]["contract_sha256"] = integrations.canonical_digest(packet["contract"])
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}):
            self.assertEqual(self.preview()[1].get("error"), "invalid_merge_comparison")

    def _config(self):
        return runner_config.RunnerConfig(
            state_dir=self.hub.state,
            db_path=self.hub.state / "runner.sqlite3",
        )

    def test_crlf_logs_matching_omb_common_are_accepted(self):
        packet = deepcopy(self.packet)
        for index, raw in enumerate((PASS, FAIL)):
            crlf = raw.replace("\n", "\r\n")
            pinned = crlf.replace("0.4s", "0s").replace("0.2s", "0s")
            packet["results"][index].update(log=crlf, log_sha256=digest(crlf))
            packet["contract"]["controls"][index]["transcript_sha256"] = digest(pinned)
        self.write(packet)
        selection = deepcopy(self.selection)
        selection[str(self.hub.repo.resolve())]["contract_sha256"] = integrations.canonical_digest(
            packet["contract"]
        )
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}):
            code, preview = self.preview()
        self.assertEqual(code, 0, preview)
        self.assertIn("comparison_sha256", preview["merge_candidate"])

    def test_symlink_script_and_profile_are_rejected(self):
        h = self.hub
        h.git("switch", "-q", "-c", "symlink-ref", h.base_sha)
        reference = h.commit("src/feature.py", "n = 1")
        h.git("switch", "-q", "-c", "symlink-cand", h.base_sha)
        h.commit("runner/real.py", "print('real')")
        link_path = h.repo / "runner/check.py"
        link_path.symlink_to("real.py")
        h.git("add", "--", "runner/check.py")
        h.git("commit", "-q", "-m", "symlink script")
        commands = [f"docker run {IMAGE} unit", f"docker run {IMAGE} runner/check.py"]
        profile = h.profile()
        profile["verification_policy"]["stages"]["merge"]["test_commands"] = commands
        head = h.commit(".omb-runner.json", json.dumps(profile))
        combined = h.git("merge-tree", "--write-tree", head, reference)
        h.git("switch", "-q", "-c", "symlink-main", h.base_sha)
        h.git("merge", "-q", "--no-ff", "--no-edit", head)
        sha = h.git("rev-parse", "HEAD")
        contract = deepcopy(self.packet["contract"])
        contract.update(
            reference_sha=reference,
            script="runner/check.py",
            script_sha256=digest("real.py"),
        )
        for index, command in enumerate(commands):
            contract["controls"][index]["command_sha256"] = digest(command)
        packet = dict(
            contract=contract, head_sha=head, combined_tree=combined,
            profile_sha256=digest(json.dumps(profile)),
            results=[
                dict(row, command_sha256=digest(cmd))
                for row, cmd in zip(self.packet["results"], commands)
            ],
        )
        path = self.path.parent / (head + ".json")
        path.write_text(json.dumps(packet))
        path.chmod(0o600)
        selection = {
            str(h.repo.resolve()): dict(
                directory=str(self.path.parent),
                contract_sha256=integrations.canonical_digest(contract),
            )
        }
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}):
            code, rejected = h.merge_review(sha, "--preview-policy")
        self.assertEqual((code, rejected.get("error")), (2, "invalid_merge_comparison"))
        with self.assertRaises(ValueError):
            merge_comparison._regular_blob(h.repo, head, "runner/check.py")

        # Sibling: symlink .omb-runner.json must also be rejected.
        h.git("switch", "-q", "-c", "symlink-profile", h.base_sha)
        h.commit("real-profile.json", json.dumps(profile))
        (h.repo / ".omb-runner.json").unlink()
        (h.repo / ".omb-runner.json").symlink_to("real-profile.json")
        h.git("add", "--", ".omb-runner.json")
        h.git("commit", "-q", "-m", "symlink profile")
        prof_head = h.git("rev-parse", "HEAD")
        with self.assertRaises(ValueError):
            merge_comparison._regular_blob(h.repo, prof_head, ".omb-runner.json")
        h.git("switch", "-q", "main")

    def test_non_canonical_script_paths_are_rejected(self):
        h = self.hub
        h.git("switch", "-q", "-c", "ref-mod-script", self.head)
        reference = h.commit("runner/check.py", "raise RuntimeError('changed')")
        h.git("switch", "-q", "main")
        combined = h.git("merge-tree", "--write-tree", self.head, reference)
        for alias in ("./runner/check.py", "runner//check.py", "runner/./check.py"):
            with self.subTest(script=alias):
                packet = deepcopy(self.packet)
                packet["contract"]["reference_sha"] = reference
                packet["contract"]["script"] = alias
                packet["combined_tree"] = combined
                self.reject_pinned(packet)

    def test_linked_worktree_cache_recheck_uses_current_checkout_selection(self):
        code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, first)
        wt = self.hub.repo.parent / "linked-wt"
        self.hub.git("worktree", "add", "--detach", str(wt), self.sha)
        selection = {
            str(wt.resolve()): dict(
                directory=str(self.path.parent),
                contract_sha256=integrations.canonical_digest(self.packet["contract"]),
            )
        }
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}):
            code, cached = self.hub.runner(
                "review", "--repo", str(wt), "--stage", "merge",
                "--base", self.hub.base_sha, "--candidate-sha", self.sha,
            )
        self.assertEqual(code, 0, cached)
        self.assertEqual(cached["run_id"], first["run_id"])
        self.assertEqual(cached["state"], "DONE")

    def test_early_blocked_runs_preserve_original_reason_and_reject_tampered_done(self):
        cfg = self._config()
        code, result = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, result)
        run_id = result["run_id"]
        now = int(time.time())

        # Case 1: INIT blocked without gate_summary (current_sha stays at base_sha).
        with closing(store.connect(cfg.db_path)) as conn:
            orig = store.load_run(conn, run_id)
            ctx_init = deepcopy(orig["context"])
            ctx_init["gate_summary"] = None
            store.create_run(
                conn, run_id="init-blocked", plan_id="p", task_id="t",
                repo_root=orig["repo_root"], base_sha=self.hub.base_sha,
                context=ctx_init, authorized=True, max_retries=0, now=now,
            )
            store.commit_step(
                conn, "init-blocked", next_state="BLOCKED", reason="resolve_catalog_failed",
                context=ctx_init, now=now,
            )
            init_run = store.load_run(conn, "init-blocked")
            merge_comparison.recheck(cfg, init_run)
            self.assertEqual(init_run["current_sha"], self.hub.base_sha)

            # Case 2: INIT blocked by merge_gui_required (gate_summary lacks merge_comparison).
            ctx_gui = deepcopy(orig["context"])
            ctx_gui["gate_summary"] = {
                "passed": False,
                "checks": {"merge_gui": {"gui-bg": {"verdict": "missing"}}},
                "failures": [{"gate": "merge_gui", "role": "gui-bg", "verdict": "missing"}],
            }
            store.create_run(
                conn, run_id="gui-blocked", plan_id="p", task_id="t",
                repo_root=orig["repo_root"], base_sha=self.hub.base_sha,
                context=ctx_gui, authorized=True, max_retries=0, now=now,
            )
            store.commit_step(
                conn, "gui-blocked", next_state="BLOCKED", reason="merge_gui_required",
                context=ctx_gui, now=now,
            )
            gui_run = store.load_run(conn, "gui-blocked")
            merge_comparison.recheck(cfg, gui_run)

            # Negative: forged passing merge_gui summary or DONE missing merge_comparison must fail.
            forged = deepcopy(gui_run)
            forged["context"]["gate_summary"] = {"passed": True, "checks": {"merge_gui": {}}, "failures": []}
            with self.assertRaises(merge_comparison.RunnerError):
                merge_comparison.recheck(cfg, forged)
            tampered_done = deepcopy(orig)
            tampered_done["context"]["gate_summary"]["checks"].pop("merge_comparison")
            with self.assertRaises(merge_comparison.RunnerError):
                merge_comparison.recheck(cfg, tampered_done)
            reverted_done = deepcopy(orig)
            reverted_done["current_sha"] = self.hub.base_sha
            with self.assertRaises(merge_comparison.RunnerError):
                merge_comparison.recheck(cfg, reverted_done)

        resumed_gui = self.hub.runner("resume", "--run-id", "gui-blocked")
        self.assertNotIn("error", resumed_gui[1], resumed_gui)
        self.assertEqual(resumed_gui[1]["state"], "BLOCKED")
        resumed_init = self.hub.runner("resume", "--run-id", "init-blocked")
        self.assertNotIn("error", resumed_init[1], resumed_init)
        self.assertEqual(resumed_init[1]["state"], "BLOCKED")
        with closing(store.connect(cfg.db_path)) as conn:
            self.assertEqual(store.list_transition_events(conn, "gui-blocked")[-1]["reason"], "merge_gui_required")
            self.assertEqual(store.list_transition_events(conn, "init-blocked")[-1]["reason"], "resolve_catalog_failed")

    def test_active_verifying_gating_and_due_quota_block_cleanly_on_missing_or_changed_comparison(self):
        cfg = self._config()
        code, result = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, result)
        now = int(time.time())
        with closing(store.connect(cfg.db_path)) as conn:
            orig = store.load_run(conn, result["run_id"])
            for rid, state, extra_ctx in (
                ("active-verify", "VERIFYING", {}),
                ("active-gate", "GATING", {}),
                ("due-quota-1", "PAUSED_QUOTA", {"paused_from_state": "VERIFYING"}),
                ("due-quota-2", "PAUSED_QUOTA", {"paused_from_state": "INIT"}),
            ):
                ctx = deepcopy(orig["context"])
                ctx["gate_summary"] = None
                ctx.update(extra_ctx)
                if rid == "due-quota-2":
                    ctx.pop("merge_comparison", None)
                    ctx["merge_candidate"] = dict(ctx["merge_candidate"])
                    ctx["merge_candidate"].pop("comparison_sha256", None)
                store.create_run(
                    conn, run_id=rid, plan_id="p", task_id="t",
                    repo_root=orig["repo_root"], base_sha=self.hub.base_sha,
                    context=ctx, authorized=True, max_retries=0, now=now - 10,
                )
                if state in ("VERIFYING", "GATING"):
                    store.commit_step(conn, rid, next_state="PLAN_VALIDATED", reason="t", context=ctx, now=now - 9)
                    store.commit_step(conn, rid, next_state="MODEL_SELECTED", reason="t", context=ctx, now=now - 8)
                    store.commit_step(conn, rid, next_state="EXECUTING", reason="t", context=ctx, now=now - 7)
                    store.commit_step(conn, rid, next_state="VERIFYING", reason="t", context=ctx,
                                      current_sha=self.sha, now=now - 6)
                    if state == "GATING":
                        store.commit_step(conn, rid, next_state="GATING", reason="t", context=ctx, now=now - 5)
                else:
                    store.commit_step(
                        conn, rid, next_state="PAUSED_QUOTA", reason="quota_429",
                        context=ctx, pause_reason="quota_429", resume_after=now - 1,
                        current_sha=self.sha, now=now - 5,
                    )

        # Missing env selection during resume --due must block due-quota-1 cleanly and still process due-quota-2.
        clean_env = {k: v for k, v in os.environ.items() if k != merge_comparison.VARIABLE}
        with patch.dict(os.environ, clean_env, clear=True):
            code, due_out = self.hub.runner("resume", "--due")
        self.assertEqual(code, 0, due_out)
        by_id = {r["run_id"]: r for r in due_out["runs"]}
        self.assertEqual(by_id["due-quota-1"]["state"], "BLOCKED")
        self.assertIsNone(by_id["due-quota-1"]["resume_after"])
        self.assertIn("due-quota-2", by_id)

        # Active VERIFYING with deleted file and GATING with modified file must transition to BLOCKED.
        with closing(store.connect(cfg.db_path)) as conn:
            self.path.unlink()
            v_summary = state_machine.drive(conn, cfg, "active-verify", now_fn=lambda: now)
            self.assertEqual(v_summary["state"], "BLOCKED")
            v_events = store.list_transition_events(conn, "active-verify")
            self.assertEqual(v_events[-1]["reason"], "invalid_merge_comparison")

            modified = deepcopy(self.packet)
            modified["results"][0]["log"] = PASS.replace("0.4s", "0.9s")
            modified["results"][0]["log_sha256"] = digest(modified["results"][0]["log"])
            self.write(modified)
            g_summary = state_machine.drive(conn, cfg, "active-gate", now_fn=lambda: now)
            self.assertEqual(g_summary["state"], "BLOCKED")
            g_events = store.list_transition_events(conn, "active-gate")
            self.assertEqual(g_events[-1]["reason"], "stale_merge_comparison")

    def test_prompt_truncation_keeps_usage_restrictions_in_prompt_and_artifact(self):
        h = self.hub
        catalog = h.state.parent / "catalog.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol",
            "executor": "codex",
            "model": "test-premium-model",
            "effort": "high",
            "environment": "local",
            "quota_group": "test-premium",
            "availability": "available",
        }]}), encoding="utf-8")
        changed = fixtures.collect_changed_paths(h.repo, h.base_sha, self.sha, merge=True)
        default_evidence = [f"{path}: verified callers and tests" for path in changed]
        prompts = []
        original_finalize = verifiers.code_review._finalize_bounded_prompt

        def tight_finalize(entries, *, max_bytes, overflow_path):
            fixed = max(0, len(entries) - 1)
            for text, shrink, offload_path, _full in entries:
                if shrink:
                    ref = f" — 전체 내용은 {offload_path}에서 직접 확인하라" if offload_path else ""
                    fixed += len(f"\n... [PROMPT SECTION TRUNCATED{ref}]".encode())
                else:
                    fixed += len(text.encode())
            return original_finalize(entries, max_bytes=fixed, overflow_path=overflow_path)

        def fake_cli(request, _config):
            prompts.append(request.prompt)
            return fixtures.CliResult(
                status="ok", exit_code=0, session_id=None,
                stdout_log_path=None, stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": self.sha, "evidence": default_evidence,
                    "unverified_items": [], "next_action": None,
                },
            )

        with patch.object(verifiers.code_review, "_finalize_bounded_prompt", side_effect=tight_finalize), \
             patch.object(verifiers, "run_cli", side_effect=fake_cli):
            code, result = h.merge_review(self.sha, "--catalog", str(catalog))
        self.assertEqual(code, 0, result)
        self.assertEqual(len(prompts), 3)
        for prompt in prompts:
            self.assertIn("후보 자체의 필수 시험이나 참조 PR의 병합 판정을 대신할 수 없다", prompt)
            self.assertIn("unverified_items", prompt)
            self.assertNotIn("stale logs", prompt)
        logs_dir = h.state / "runs" / result["run_id"] / "logs"
        artifacts = list(logs_dir.glob("merge-review-comparison-*.json"))
        self.assertEqual(len(artifacts), 1)
        data = json.loads(artifacts[0].read_text())
        self.assertIn("후보 자체의 필수 시험이나 참조 PR의 병합 판정을 대신할 수 없다", data["usage_restrictions"])

    def _make_due_quota(self, run_id):
        cfg = self._config()
        now = int(time.time())
        with closing(store.connect(cfg.db_path)) as conn:
            run = store.load_run(conn, run_id)
            ctx = deepcopy(run["context"])
            ctx["gate_summary"] = None
            ctx["paused_from_state"] = "VERIFYING"
            with store.transaction(conn):
                conn.execute(
                    "UPDATE runs SET state='PAUSED_QUOTA', pause_reason='quota_429', resume_after=?,"
                    " context_json=?, updated_at=? WHERE run_id=?",
                    (now - 10, json.dumps(ctx, ensure_ascii=False), now - 10, run_id),
                )

    def _add_malformed_due_run(self, name):
        cfg = self._config()
        now = int(time.time())
        with closing(store.connect(cfg.db_path)) as conn:
            ctx = {"task_snapshot": None}
            store.create_run(
                conn, run_id=name, plan_id="p", task_id="t",
                repo_root=str(self.hub.repo), base_sha=self.hub.base_sha,
                context=ctx, authorized=True, max_retries=0, now=now - 10,
            )
            store.commit_step(
                conn, name, next_state="PAUSED_QUOTA", reason="quota_429",
                context=ctx, pause_reason="quota_429", resume_after=now - 1,
                current_sha=self.sha, now=now - 10,
            )

    def test_done_completion_verdict_rejects_corrupt_records_for_bound_and_default_runs(self):
        cfg = self._config()
        code, bound = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, bound)
        with patch.dict(os.environ, {merge_comparison.VARIABLE: '{"other": {}}'}):
            code, plain = self.hub.run_deep_review(self.sha, check_reuse=False)
        self.assertEqual(code, 0, plain)
        self.assertNotIn("comparison_sha256", plain["merge_candidate"])
        self.assertNotEqual(bound["run_id"], plain["run_id"])

        def pop_summary(ctx):
            ctx.pop("gate_summary", None)

        def set_null_summary(ctx):
            ctx["gate_summary"] = None

        def set_failed(ctx):
            ctx["gate_summary"]["passed"] = False

        def pop_checks(ctx):
            ctx["gate_summary"].pop("checks", None)

        def pop_failures(ctx):
            ctx["gate_summary"].pop("failures", None)

        def nonempty_failures(ctx):
            ctx["gate_summary"]["failures"].append({"gate": "verification"})

        def bad_base(ctx):
            ctx["review_base_sha"] = "0" * 40

        def bad_policy(ctx):
            ctx["merge_candidate"]["policy_sha256"] = "0" * 64

        def bad_version(ctx):
            ctx["merge_candidate"]["merge_findings_version"] = 0

        def failed_role(ctx):
            ctx["verification_results"]["code-reviewer"]["verdict"] = "fail"

        def missing_role(ctx):
            ctx["verification_results"].pop("code-reviewer", None)

        def bad_checked_sha(ctx):
            ctx["verification_results"]["code-reviewer"]["checked_sha"] = "0" * 40

        def empty_evidence(ctx):
            ctx["verification_results"]["code-reviewer"]["evidence"] = []

        def missing_gate_role(ctx):
            ctx["gate_summary"]["checks"].pop("verifying", None)

        def failed_gate_test(ctx):
            ctx["gate_summary"]["checks"]["verification"][0]["exit_code"] = 1

        def bad_preflight(ctx):
            ctx["verification_preflight"]["candidate_sha"] = "0" * 40

        mutations = [
            ("missing_summary", pop_summary), ("null_summary", set_null_summary),
            ("passed_false", set_failed), ("missing_checks", pop_checks),
            ("missing_failures", pop_failures), ("nonempty_failures", nonempty_failures),
            ("wrong_base", bad_base), ("wrong_policy", bad_policy),
            ("wrong_version", bad_version), ("failed_role", failed_role),
            ("missing_role", missing_role), ("wrong_checked_sha", bad_checked_sha),
            ("empty_evidence", empty_evidence), ("missing_gate_role", missing_gate_role),
            ("failed_gate_test", failed_gate_test), ("bad_preflight", bad_preflight),
        ]
        for bound_run, env, label in (
            (bound, self.selection, "bound"),
            (plain, {"other": {}}, "default"),
        ):
            for name, mutate in mutations:
                with self.subTest(mode=label, mutation=name):
                    run_id = bound_run["run_id"]
                    with closing(store.connect(cfg.db_path)) as conn:
                        original = store.load_run(conn, run_id)
                    corrupted = deepcopy(original)
                    mutate(corrupted["context"])
                    with closing(store.connect(cfg.db_path)) as conn:
                        with store.transaction(conn):
                            conn.execute(
                                "UPDATE runs SET context_json=? WHERE run_id=?",
                                (json.dumps(corrupted["context"], ensure_ascii=False), run_id),
                            )
                        before = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
                    try:
                        with patch.dict(
                            os.environ, {merge_comparison.VARIABLE: json.dumps(env)},
                        ), patch.object(
                            verifiers, "run_cli",
                            side_effect=AssertionError("corrupt completion must not call a model"),
                        ):
                            resume_code, resumed = self.hub.runner("resume", "--run-id", run_id)
                            review_code, reviewed = self.hub.merge_review(self.sha)
                        self.assertEqual(resume_code, 2, resumed)
                        self.assertTrue(resumed.get("error"))
                        self.assertEqual(review_code, 2, reviewed)
                        self.assertTrue(reviewed.get("error"))
                        with closing(store.connect(cfg.db_path)) as conn:
                            after_row = store.load_run(conn, run_id)
                            after = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
                        self.assertEqual(after_row["context"], corrupted["context"])
                        self.assertEqual(after_row["state"], "DONE")
                        self.assertEqual(after, before)
                    finally:
                        with closing(store.connect(cfg.db_path)) as conn:
                            with store.transaction(conn):
                                conn.execute(
                                    "UPDATE runs SET context_json=? WHERE run_id=?",
                                    (json.dumps(original["context"], ensure_ascii=False), run_id),
                                )

    def test_gating_revalidates_comparison_material_before_commit(self):
        original_gating = state_machine.HANDLERS["GATING"]
        armed = {"on": False, "tripped": False}
        real_repo_status = state_machine.integrations.repo_status

        def withdrawing_status(config, repo):
            result = real_repo_status(config, repo)
            if armed["on"] and not armed["tripped"] and self.path.exists():
                self.path.unlink()
                armed["tripped"] = True
            return result

        def gating(conn, config, run, now_fn):
            armed["on"] = True
            return original_gating(conn, config, run, now_fn)

        saved = self.path.read_bytes()
        try:
            with patch.dict(state_machine.HANDLERS, GATING=gating), patch.object(
                state_machine.integrations, "repo_status", side_effect=withdrawing_status,
            ):
                code, result = self.hub.run_deep_review(self.sha, check_reuse=False)
        finally:
            self.path.write_bytes(saved)
            self.path.chmod(0o600)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertTrue(armed["tripped"])
        self.assertFalse((result.get("gate_summary") or {}).get("passed"))
        cfg = self._config()
        with closing(store.connect(cfg.db_path)) as conn:
            events = store.list_transition_events(conn, result["run_id"])
            self.assertEqual(events[-1]["reason"], "invalid_merge_comparison")
            run = store.load_run(conn, result["run_id"])
            self.assertEqual(run["context"]["merge_comparison_block"]["reason"], "invalid_merge_comparison")

    def test_restored_comparison_evidence_converges_to_one_new_review_and_preserves_history(self):
        cfg = self._config()
        code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, first)
        old_id = first["run_id"]
        self._make_due_quota(old_id)
        self.path.unlink()
        code, due = self.hub.runner("resume", "--due")
        self.assertEqual(code, 0, due)
        by_id = {row["run_id"]: row for row in due["runs"]}
        self.assertEqual(by_id[old_id]["state"], "BLOCKED")
        with closing(store.connect(cfg.db_path)) as conn:
            events = store.list_transition_events(conn, old_id)
            self.assertEqual(events[-1]["reason"], "invalid_merge_comparison")
            run = store.load_run(conn, old_id)
            self.assertEqual(run["context"]["merge_comparison_block"]["reason"], "invalid_merge_comparison")

        # Evidence must be valid before a model call or new review is allowed.
        with patch.object(
            verifiers, "run_cli", side_effect=AssertionError("missing evidence must not call a model"),
        ):
            before_code, before = self.hub.merge_review(self.sha)
        self.assertEqual(before_code, 2, before)
        self.assertEqual(before.get("error"), "invalid_merge_comparison")

        self.write(self.packet)
        code, preview = self.preview()
        self.assertEqual(code, 0, preview)
        code, restored = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, restored)
        self.assertEqual(restored["state"], "DONE")
        self.assertNotEqual(restored["run_id"], old_id)
        with closing(store.connect(cfg.db_path)) as conn:
            old_row = store.load_run(conn, old_id)
            new_row = store.load_run(conn, restored["run_id"])
            events = store.list_transition_events(conn, old_id)
            count = conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0]
        self.assertEqual(old_row["state"], "BLOCKED")
        self.assertEqual(events[-1]["reason"], "invalid_merge_comparison")
        self.assertEqual(new_row["context"].get("retry_of_comparison_run"), old_id)
        self.assertEqual(count, 2)

        catalog = self.hub.state.parent / "catalog.json"
        with patch.object(
            verifiers, "run_cli", side_effect=AssertionError("completed retry must be reused"),
        ):
            code, again = self.hub.runner(
                "review", "--repo", str(self.hub.repo), "--stage", "merge",
                "--base", self.hub.base_sha, "--candidate-sha", self.sha,
                "--catalog", str(catalog),
            )
        self.assertEqual(code, 0, again)
        self.assertEqual(again["run_id"], restored["run_id"])
        self.assertEqual(again["state"], "DONE")
        with closing(store.connect(cfg.db_path)) as conn:
            after = conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0]
        self.assertEqual(after, 2)

    def test_missing_selection_block_records_cause_and_recovers_after_restore(self):
        cfg = self._config()
        code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, first)
        old_id = first["run_id"]
        self._make_due_quota(old_id)
        clean_env = {k: v for k, v in os.environ.items() if k != merge_comparison.VARIABLE}
        with patch.dict(os.environ, clean_env, clear=True):
            code, due = self.hub.runner("resume", "--due")
        self.assertEqual(code, 0, due)
        by_id = {row["run_id"]: row for row in due["runs"]}
        self.assertEqual(by_id[old_id]["state"], "BLOCKED")
        with closing(store.connect(cfg.db_path)) as conn:
            events = store.list_transition_events(conn, old_id)
            self.assertEqual(events[-1]["reason"], "stale_merge_comparison")
            run = store.load_run(conn, old_id)
            self.assertEqual(run["context"]["merge_comparison_block"]["reason"], "stale_merge_comparison")
        self.assertEqual(self.preview()[0], 0)
        code, restored = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, restored)
        self.assertNotEqual(restored["run_id"], old_id)
        with closing(store.connect(cfg.db_path)) as conn:
            old_row = store.load_run(conn, old_id)
            new_row = store.load_run(conn, restored["run_id"])
        self.assertEqual(old_row["state"], "BLOCKED")
        self.assertEqual(new_row["context"].get("retry_of_comparison_run"), old_id)

    def test_comparison_recovery_does_not_bypass_confirmed_findings_or_other_blocks(self):
        cfg = self._config()
        code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, first)
        old_id = first["run_id"]
        self._make_due_quota(old_id)
        self.path.unlink()
        self.assertEqual(self.hub.runner("resume", "--due")[0], 0)
        self.write(self.packet)

        for label in ("confirmed_fail", "blocker_finding", "no_comparison_marker"):
            with self.subTest(case=label):
                with closing(store.connect(cfg.db_path)) as conn:
                    original = store.load_run(conn, old_id)
                changed = deepcopy(original["context"])
                if label == "confirmed_fail":
                    changed["verification_results"]["code-reviewer"]["verdict"] = "fail"
                    changed["verification_results"]["code-reviewer"]["findings"] = ["BLOCKER: confirmed"]
                elif label == "blocker_finding":
                    changed["verification_results"]["code-reviewer"]["findings"] = ["SHOULD_FIX: kept"]
                else:
                    changed.pop("merge_comparison_block", None)
                with closing(store.connect(cfg.db_path)) as conn:
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET context_json=? WHERE run_id=?",
                            (json.dumps(changed, ensure_ascii=False), old_id),
                        )
                    before = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
                try:
                    with patch.object(
                        verifiers, "run_cli",
                        side_effect=AssertionError("non-transient block must not launch a new review"),
                    ):
                        code, reused = self.hub.merge_review(self.sha)
                    self.assertEqual(code, 1, reused)
                    self.assertEqual(reused["run_id"], old_id)
                    self.assertEqual(reused["state"], "BLOCKED")
                    with closing(store.connect(cfg.db_path)) as conn:
                        after = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
                    self.assertEqual(after, before)
                finally:
                    with closing(store.connect(cfg.db_path)) as conn:
                        with store.transaction(conn):
                            conn.execute(
                                "UPDATE runs SET context_json=? WHERE run_id=?",
                                (json.dumps(original["context"], ensure_ascii=False), old_id),
                            )

    def test_concurrent_resume_block_race_keeps_due_batch_and_latest_state(self):
        cfg = self._config()
        code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, first)
        old_id = first["run_id"]
        self._make_due_quota(old_id)
        self._add_malformed_due_run("due-second")
        self.path.unlink()
        now = int(time.time())
        real_recheck = merge_comparison.recheck
        raced = {"done": False}

        def racing_recheck(config, run, repo_root=None):
            if run["run_id"] == old_id and not raced["done"]:
                raced["done"] = True
                with closing(store.connect(cfg.db_path)) as other:
                    other_run = store.load_run(other, old_id)
                    other_ctx = deepcopy(other_run["context"])
                    store.commit_step(
                        other, old_id, next_state="BLOCKED", reason="invalid_merge_comparison",
                        context=other_ctx, pause_reason=None, resume_after=None, now=now,
                    )
            return real_recheck(config, run, repo_root=repo_root)

        with patch.object(merge_comparison, "recheck", side_effect=racing_recheck):
            code, due = self.hub.runner("resume", "--due")
        self.assertEqual(code, 0, due)
        by_id = {row["run_id"]: row for row in due["runs"]}
        self.assertEqual(by_id[old_id]["state"], "BLOCKED")
        self.assertEqual(by_id["due-second"]["state"], "BLOCKED")
        with closing(store.connect(cfg.db_path)) as conn:
            events = store.list_transition_events(conn, old_id)
            blocked_events = [e for e in events if e["to_state"] == "BLOCKED" and e["from_state"] == "PAUSED_QUOTA"]
            self.assertEqual(len(blocked_events), 1)

        # Race after a successful recheck but before the resume transition commit.
        with closing(store.connect(cfg.db_path)) as conn:
            ctx = {"task_snapshot": {"task_id": "T", "write_paths": [], "resources": []},
                   "paused_from_state": "EXECUTING"}
            store.create_run(
                conn, run_id="race-success", plan_id="p", task_id="t",
                repo_root=str(self.hub.repo), base_sha=self.hub.base_sha,
                context=ctx, authorized=True, max_retries=0, now=now - 10,
            )
            store.commit_step(
                conn, "race-success", next_state="PAUSED_QUOTA", reason="quota_429",
                context=ctx, pause_reason="quota_429", resume_after=now - 1,
                current_sha=self.sha, now=now - 10,
            )
        raced2 = {"done": False}

        def race_success(config, run, repo_root=None):
            if run["run_id"] == "race-success" and not raced2["done"]:
                raced2["done"] = True
                with closing(store.connect(cfg.db_path)) as other:
                    other_run = store.load_run(other, "race-success")
                    other_ctx = deepcopy(other_run["context"])
                    store.commit_step(
                        other, "race-success", next_state="BLOCKED", reason="invalid_merge_comparison",
                        context=other_ctx, pause_reason=None, resume_after=None, now=now,
                    )
            return real_recheck(config, run, repo_root=repo_root)

        with closing(store.connect(cfg.db_path)) as conn, patch.object(
            merge_comparison, "recheck", side_effect=race_success,
        ):
            result = state_machine.resume_run(conn, cfg, "race-success", now_fn=lambda: now)
        self.assertEqual(result["state"], "BLOCKED")
        with closing(store.connect(cfg.db_path)) as conn:
            events = store.list_transition_events(conn, "race-success")
            blocked_events = [e for e in events if e["to_state"] == "BLOCKED" and e["from_state"] == "PAUSED_QUOTA"]
            self.assertEqual(len(blocked_events), 1)

    def test_symlink_loop_comparison_root_blocks_run_and_due_batch_continues(self):
        cfg = self._config()
        code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, first)
        old_id = first["run_id"]
        self._make_due_quota(old_id)
        self._add_malformed_due_run("loop-second")
        loop = self.path.parent / "loop"
        os.symlink("loop2", loop)
        os.symlink("loop", self.path.parent / "loop2")
        selection = {
            str(self.hub.repo.resolve()): dict(
                directory=str(loop),
                contract_sha256=integrations.canonical_digest(self.packet["contract"]),
            )
        }
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}):
            self.assertEqual(self.preview()[1].get("error"), "invalid_merge_comparison")
            code, due = self.hub.runner("resume", "--due")
        self.assertEqual(code, 0, due)
        by_id = {row["run_id"]: row for row in due["runs"]}
        self.assertEqual(by_id[old_id]["state"], "BLOCKED")
        self.assertEqual(by_id["loop-second"]["state"], "BLOCKED")
        with closing(store.connect(cfg.db_path)) as conn:
            events = store.list_transition_events(conn, old_id)
            self.assertEqual(events[-1]["reason"], "invalid_merge_comparison")

    def test_command_tokens_match_quoted_image_relative_script_and_pinned_pipeline(self):
        image = IMAGE
        script = "runner/scripts/assessment_unittest.py"
        self.assertTrue(merge_comparison._command_uses_image(
            f'docker run "{image}" python3 ./runner/check.py', image,
        ))
        self.assertTrue(merge_comparison._command_uses_image(
            f"docker run '{image}' python3 runner/check.py", image,
        ))
        self.assertTrue(merge_comparison._command_runs_script(
            f'docker run "{image}" python3 -I -B ./runner/check.py', image, "runner/check.py",
        ))
        pipeline = (
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | '
            f'docker run --rm -i --mount "type=bind,src=$PWD,dst=/candidate,readonly" '
            f'{image} python3 -I -B -'
        )
        self.assertTrue(merge_comparison._command_uses_image(pipeline, image))
        self.assertTrue(merge_comparison._command_runs_script(pipeline, image, script))
        for bad in (
            f'docker run {image} echo runner/check.py',
            f'docker run {image} python3 -c "runner/check.py"',
            f'echo runner/check.py && docker run {image} unit',
            f'docker run {image} python3 runner/check.py.bak',
            f'docker run {image} python3 true # ./runner/check.py',
            f'echo "runner/check.py" | docker run -i {image} python3 -I -B -',
            f'git cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run -i {image} python3 -I -B -',
        ):
            with self.subTest(command=bad):
                self.assertFalse(
                    merge_comparison._command_runs_script(bad, image, "runner/check.py"),
                )
        self.assertFalse(merge_comparison._command_runs_script(
            (
                f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | '
                f'docker run --rm --mount "type=bind,src=$PWD,dst=/candidate,readonly" '
                f'{image} python3 -I -B -'
            ),
            image, script,
        ))
        self.assertFalse(merge_comparison._command_uses_image(f'echo "{image}"', image))
        self.assertFalse(merge_comparison._command_uses_image(f'docker run {image}-other unit', image))
        with self.assertRaises(ValueError):
            merge_comparison._command_uses_image(f'docker run {image} $(echo x) unit', image)

    def _build_preview_case(
        self,
        tag,
        commands,
        *,
        script="runner/check.py",
        names=("positive", "negative"),
        version=1,
        purposes=None,
        logs=(PASS, FAIL),
        image=IMAGE,
        reference=None,
    ):
        h = self.hub
        if reference is None:
            reference = self.packet["contract"]["reference_sha"]
        h.git("switch", "-q", "-c", f"cmp-{tag}", h.base_sha)
        h.commit(script, "raise ValueError('not for direct execution')")
        profile = h.profile()
        profile["verification_policy"]["stages"]["merge"]["test_commands"] = list(commands)
        head = h.commit(".omb-runner.json", json.dumps(profile))
        combined = h.git("merge-tree", "--write-tree", head, reference)
        h.git("switch", "-q", "-c", f"cmp-main-{tag}", h.base_sha)
        h.git("merge", "-q", "--no-ff", "--no-edit", head)
        sha = h.git("rev-parse", "HEAD")
        contract = dict(
            version=version,
            base_sha=h.base_sha,
            reference_sha=reference,
            image=image,
            script=script,
            script_sha256=digest((h.repo / script).read_text()),
            controls=[],
            review_topics=["stale logs"],
        )
        results = []
        for idx, (command, log) in enumerate(zip(commands, logs)):
            exit_code = 1 if "FAILED (failures=" in log else 0
            failures = 1 if exit_code else 0
            pinned = log.replace("0.4s", "0s").replace("0.2s", "0s")
            spec = dict(
                name=names[idx],
                tests=1,
                failures=failures,
                command_sha256=digest(command),
                transcript_sha256=digest(pinned),
            )
            if purposes is not None and purposes[idx] is not None:
                spec["purpose"] = purposes[idx]
            contract["controls"].append(spec)
            results.append(dict(
                log=log,
                log_sha256=digest(log),
                exit_code=exit_code,
                command_sha256=digest(command),
                timed_out=False,
            ))
        packet = dict(
            contract=contract,
            head_sha=head,
            combined_tree=combined,
            profile_sha256=digest(json.dumps(profile)),
            results=results,
        )
        path = self.path.parent / (head + ".json")
        path.write_text(json.dumps(packet))
        path.chmod(0o600)
        selection = {
            str(h.repo.resolve()): dict(
                directory=str(self.path.parent),
                contract_sha256=integrations.canonical_digest(contract),
            )
        }
        return sha, selection

    def test_command_purpose_and_script_matching_api(self):
        image56 = "python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149"
        cmd56_experiments = (
            "docker run --rm --init --pull never --network none --read-only --cap-drop ALL "
            "--security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m "
            '--mount "type=bind,src=$PWD,dst=/candidate,readonly" -w /candidate/runner -e HOME=/tmp '
            "--label omb-runner.unittest=experiments -e PYTHONPATH=src:test -e PYTHONDONTWRITEBYTECODE=1 "
            f"{image56} python3 -B -m unittest discover -s test -p 'test_experiment*.py' -v"
        )
        cmd56_assessment = (
            'git --no-replace-objects cat-file blob "${OMB_DIFF_BASE}:runner/scripts/assessment_unittest.py" | '
            "docker run --rm --init --pull never --network none --read-only --cap-drop ALL "
            "--security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m "
            '--mount "type=bind,src=$PWD,dst=/candidate,readonly" -w /candidate/runner -e HOME=/tmp -i '
            "--label omb-runner.unittest=assessment "
            f"{image56} python3 -I -B -"
        )
        self.assertTrue(merge_comparison._command_uses_image(cmd56_experiments, image56))
        self.assertFalse(merge_comparison._command_runs_script(cmd56_experiments, image56, "runner/scripts/assessment_unittest.py"))
        self.assertEqual(
            merge_comparison._classify_command_purpose(cmd56_experiments, image56, "runner/scripts/assessment_unittest.py"),
            "unittest",
        )
        self.assertTrue(merge_comparison._command_uses_image(cmd56_assessment, image56))
        self.assertTrue(merge_comparison._command_runs_script(cmd56_assessment, image56, "runner/scripts/assessment_unittest.py"))
        self.assertEqual(
            merge_comparison._classify_command_purpose(cmd56_assessment, image56, "runner/scripts/assessment_unittest.py"),
            "git-stdin",
        )

        script = "runner/check.py"
        for expected_purpose, cmd in (
            ("script", f'docker run --rm "{IMAGE}" python3 -I -B runner/check.py'),
            ("script", f'docker run --rm "{IMAGE}" python3 -I -B ./runner/check.py'),
            ("git-stdin", f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm -i "{IMAGE}" python3 -I -B -'),
            ("git-stdin", f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --interactive "{IMAGE}" python3 -I -B -'),
            ("git-stdin", f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm -i --label -i "{IMAGE}" python3 -I -B -'),
        ):
            with self.subTest(valid=cmd):
                self.assertTrue(merge_comparison._command_runs_script(cmd, IMAGE, script))
                self.assertEqual(merge_comparison._classify_command_purpose(cmd, IMAGE, script), expected_purpose)

        # Legacy `docker run IMAGE unit` requires contract version int 1 and exact name "positive".
        unit_cmd = f'docker run --rm "{IMAGE}" unit'
        self.assertIsNone(merge_comparison._classify_command_purpose(unit_cmd, IMAGE, script))
        self.assertEqual(
            merge_comparison._classify_command_purpose(unit_cmd, IMAGE, script, version=1, name="positive"),
            "unittest",
        )
        for ver, nm in (
            (1, None),
            (1, "experiments"),
            (1, "other"),
            (1, "Positive"),
            (True, "positive"),
            ("1", "positive"),
            (2, "positive"),
            (2, "experiments"),
            (None, "positive"),
        ):
            with self.subTest(unit_compat=(ver, nm)):
                self.assertIsNone(
                    merge_comparison._classify_command_purpose(unit_cmd, IMAGE, script, version=ver, name=nm),
                )
        self.assertIsNone(merge_comparison._classify_command_purpose(
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm -i "{IMAGE}" unit',
            IMAGE, script, version=1, name="positive",
        ))

        for bad in (
            f'docker run --rm "{IMAGE}" python3 -I -B -m py_compile runner/check.py',
            f'docker run --rm "{IMAGE}" python3 -I -B runner/summary.py runner/check.py',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm -i "{IMAGE}" python3 runner/summary.py -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --label probe=-i "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --label -i "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --env OPT=--interactive "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --interactive=false "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --interactive=true "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm "{IMAGE}" python3 -I -B - -i',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm "{IMAGE}" python3 -I -B - --interactive',
            f'docker run --rm "{IMAGE}" python3 runner/check.py.bak',
            f'docker run --rm --entrypoint echo "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm --entrypoint=echo "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm --privileged "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm -v /tmp:/tmp "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm -u 0 "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm -- "{IMAGE}" python3 -I -B runner/check.py',
            f'env docker run --rm "{IMAGE}" python3 -I -B runner/check.py',
            f'sh -c "docker run --rm {IMAGE} python3 -I -B runner/check.py"',
            f'docker run --rm "{IMAGE}" python3 -I -B runner/check.py && echo ok',
            f'docker run --rm "{IMAGE}" python3 -I -B runner/check.py || true',
            f'docker run --rm "{IMAGE}" python3 -I -B runner/check.py; echo ok',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm -i "{IMAGE}" python3 -I -B - | cat',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm -i "{IMAGE}" python3 -I -B runner/check.py',
            f'git --no-replace-objects cat-file blob "HEAD:{script}" | docker run --rm -i "{IMAGE}" python3 -I -B -',
            f"git --no-replace-objects cat-file blob '${{OMB_DIFF_BASE}}:{script}' | docker run --rm -i \"{IMAGE}\" python3 -I -B -",
            f'git --no-replace-objects cat-file blob "\\${{OMB_DIFF_BASE}}:{script}" | docker run --rm -i "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file -p "${{OMB_DIFF_BASE}}:{script}" | docker run --rm -i "{IMAGE}" python3 -I -B -',
            f'cat runner/check.py | docker run --rm -i "{IMAGE}" python3 -I -B -',
            f'docker run --rm --label {IMAGE} otherimage python3 -I -B runner/check.py',
            f'docker run --rm -e IMG={IMAGE} otherimage python3 -I -B runner/check.py',
            f'docker run --rm --label {IMAGE} python3 -I -B runner/check.py',
            f'docker run --rm -i "{IMAGE}" python3 -I -B -',
            f'docker run --rm "{IMAGE}" python3 -I -B other.py runner/check.py',
            f'docker run --rm "{IMAGE}" python3 -I -B -- runner/check.py',
            f'docker run --rm "{IMAGE}" python3 -I -B runner/check.py # comment',
            f'docker run --rm "{IMAGE}" unit extra',
            f'docker run --rm --mount "type=bind,src=$OTHER,dst=/candidate,readonly" "{IMAGE}" python3 -I -B runner/check.py',
            f"docker run --rm --mount 'type=bind,src=$PWD,dst=/candidate,readonly' \"{IMAGE}\" python3 -I -B runner/check.py",
            f'docker run --rm -e A="${{HOME}}" "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm -e A=$HOME "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm "{IMAGE}" python3 -B -m unittest discover -s test',
        ):
            with self.subTest(not_script=bad):
                self.assertFalse(merge_comparison._command_runs_script(bad, IMAGE, script))

        for bad_purpose in (
            f'docker run --rm "{IMAGE}" python3 -I -B -m py_compile runner/check.py',
            f'docker run --rm "{IMAGE}" python3 -I -B runner/summary.py runner/check.py',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm -i "{IMAGE}" python3 runner/summary.py -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --label probe=-i "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --label -i "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --env OPT=--interactive "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm --interactive=false "{IMAGE}" python3 -I -B -',
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script}" | docker run --rm "{IMAGE}" python3 -I -B - -i',
            f'docker run --rm "{IMAGE}" python3 runner/check.py.bak',
            f'docker run --rm --entrypoint echo "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm --label {IMAGE} otherimage python3 -I -B runner/check.py',
            f'docker run --rm "{IMAGE}" python3 -I -B other.py runner/check.py',
            f'docker run --rm "{IMAGE}" unit',
            f'docker run --rm "{IMAGE}" unit extra',
        ):
            with self.subTest(no_purpose=bad_purpose):
                self.assertIsNone(merge_comparison._classify_command_purpose(bad_purpose, IMAGE, script))

        for parse_err in (
            f'docker run --rm -e A="$(id)" "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm -e A=`id` "{IMAGE}" python3 -I -B runner/check.py',
            f"docker run --rm -e A=$'x' \"{IMAGE}\" python3 -I -B runner/check.py",
            f'docker run --rm -e A=$"x" "{IMAGE}" python3 -I -B runner/check.py',
            f'docker run --rm -e A="${{OMB_DIFF_BASE:-HEAD}}" "{IMAGE}" python3 -I -B runner/check.py',
        ):
            with self.subTest(parse_error=parse_err):
                with self.assertRaises(ValueError):
                    merge_comparison._command_runs_script(parse_err, IMAGE, script)

    def test_preview_rejects_misclassified_and_ambiguous_controls(self):
        image56 = "python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149"
        script56 = "runner/scripts/assessment_unittest.py"
        cmd56_experiments = (
            "docker run --rm --init --pull never --network none --read-only --cap-drop ALL "
            "--security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m "
            '--mount "type=bind,src=$PWD,dst=/candidate,readonly" -w /candidate/runner -e HOME=/tmp '
            "--label omb-runner.unittest=experiments -e PYTHONPATH=src:test -e PYTHONDONTWRITEBYTECODE=1 "
            f"{image56} python3 -B -m unittest discover -s test -p 'test_experiment*.py' -v"
        )
        cmd56_assessment = (
            f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:{script56}" | '
            "docker run --rm --init --pull never --network none --read-only --cap-drop ALL "
            "--security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m "
            '--mount "type=bind,src=$PWD,dst=/candidate,readonly" -w /candidate/runner -e HOME=/tmp -i '
            "--label omb-runner.unittest=assessment "
            f"{image56} python3 -I -B -"
        )
        unit_ok = f'docker run --rm "{IMAGE}" python3 -B -m unittest discover -s test'
        unit_compat = f"docker run {IMAGE} unit"
        script_ok = f'docker run --rm "{IMAGE}" python3 -I -B runner/check.py'
        stdin_ok = f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm -i "{IMAGE}" python3 -I -B -'
        stdin_interactive = f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm --interactive "{IMAGE}" python3 -I -B -'
        stdin_absent = f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm "{IMAGE}" python3 -I -B -'
        stdin_label_kv = f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm --label probe=-i "{IMAGE}" python3 -I -B -'
        stdin_label_flag = f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm --label -i "{IMAGE}" python3 -I -B -'
        stdin_env_interactive = f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm --env OPT=--interactive "{IMAGE}" python3 -I -B -'
        stdin_interactive_false = f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm --interactive=false "{IMAGE}" python3 -I -B -'
        stdin_arg_after_dash = f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm "{IMAGE}" python3 -I -B - -i'

        invalid_cases = [
            ("absent-v1", [unit_ok, stdin_absent], {"version": 1}),
            ("absent-v2", [unit_ok, stdin_absent], {"version": 2, "purposes": ("unittest", "git-stdin")}),
            ("label-v1", [unit_ok, stdin_label_kv], {"version": 1}),
            ("label-v2", [unit_ok, stdin_label_kv], {"version": 2, "purposes": ("unittest", "git-stdin")}),
            ("label-flag-v1", [unit_ok, stdin_label_flag], {"version": 1}),
            ("label-flag-v2", [unit_ok, stdin_label_flag], {"version": 2, "purposes": ("unittest", "git-stdin")}),
            ("env-interactive-v2", [unit_ok, stdin_env_interactive], {"version": 2, "purposes": ("unittest", "git-stdin")}),
            ("interactive-false-v2", [unit_ok, stdin_interactive_false], {"version": 2, "purposes": ("unittest", "git-stdin")}),
            ("argument-v1", [unit_ok, stdin_arg_after_dash], {"version": 1}),
            ("argument-v2", [unit_ok, stdin_arg_after_dash], {"version": 2, "purposes": ("unittest", "git-stdin")}),
            ("compat-experiments-v1", [unit_compat, script_ok], {"names": ("experiments", "negative"), "version": 1}),
            ("compat-other-v1", [unit_compat, script_ok], {"names": ("other", "negative"), "version": 1}),
            ("compat-positive-v2", [unit_compat, script_ok], {"names": ("positive", "negative"), "version": 2, "purposes": ("unittest", "script")}),
            ("compat-experiments-v2", [unit_compat, script_ok], {"names": ("experiments", "negative"), "version": 2, "purposes": ("unittest", "script")}),
            ("compile-only", [unit_ok, f'docker run --rm "{IMAGE}" python3 -I -B -m py_compile runner/check.py'], {}),
            ("ordinary-argument", [unit_ok, f'docker run --rm "{IMAGE}" python3 -I -B runner/summary.py runner/check.py'], {}),
            ("stdin-as-data", [unit_ok, f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm -i "{IMAGE}" python3 runner/summary.py -'], {}),
            ("stdin-bad-git-source", [unit_ok, f'git cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm -i "{IMAGE}" python3 -I -B -'], {}),
            ("bak-suffix", [unit_ok, f'docker run --rm "{IMAGE}" python3 runner/check.py.bak'], {}),
            ("entrypoint-space", [unit_ok, f'docker run --rm --entrypoint echo "{IMAGE}" python3 -I -B runner/check.py'], {}),
            ("entrypoint-eq", [unit_ok, f'docker run --rm --entrypoint=echo "{IMAGE}" python3 -I -B runner/check.py'], {}),
            ("first-invalid-second-valid", [f'docker run --rm "{IMAGE}" python3 -I -B other.py runner/check.py', script_ok], {}),
            ("image-only-in-option", [unit_ok, f'docker run --rm --label {IMAGE} otherimage python3 -I -B runner/check.py'], {}),
            ("v2-missing-purpose", [unit_ok, script_ok], {"version": 2, "purposes": ("unittest", None)}),
            ("v2-changed-purpose", [unit_ok, script_ok], {"version": 2, "purposes": ("unittest", "unittest")}),
            ("v1-mismatched-purpose", [unit_ok, script_ok], {"version": 1, "purposes": ("script", "script")}),
            ("swapped-roles-v1", [cmd56_assessment, cmd56_experiments], {"names": ("experiments", "assessment"), "version": 1, "image": image56, "script": script56}),
            ("swapped-roles-v2", [cmd56_assessment, cmd56_experiments], {"names": ("experiments", "assessment"), "version": 2, "purposes": ("git-stdin", "unittest"), "image": image56, "script": script56}),
            ("experiments-script", [script_ok, stdin_ok], {"names": ("experiments", "assessment"), "version": 2, "purposes": ("script", "git-stdin")}),
            ("assessment-script", [unit_ok, script_ok], {"names": ("experiments", "assessment"), "version": 2, "purposes": ("unittest", "script")}),
            ("only-unittest", [unit_ok, f'docker run --rm "{IMAGE}" python3 -B -m unittest discover -s other'], {"version": 2, "purposes": ("unittest", "unittest")}),
            ("only-script", [f'docker run --rm "{IMAGE}" python3 -I -B ./runner/check.py', script_ok], {"version": 2, "purposes": ("script", "script")}),
            ("failing-unittest-passing-script", [unit_ok, script_ok], {"version": 2, "purposes": ("unittest", "script"), "logs": (FAIL, PASS)}),
            ("chaining", [unit_ok, f'{script_ok} && echo ok'], {}),
            ("quoted-cmd-subst", [unit_ok, f'docker run --rm -e X="$(id)" "{IMAGE}" python3 -I -B runner/check.py'], {}),
            ("env-var-subst", [unit_ok, f'docker run --rm -e X="${{HOME}}" "{IMAGE}" python3 -I -B runner/check.py'], {}),
            ("git-pipe-runs-file", [unit_ok, f'git --no-replace-objects cat-file blob "${{OMB_DIFF_BASE}}:runner/check.py" | docker run --rm -i "{IMAGE}" python3 -I -B runner/check.py'], {}),
        ]
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("preview must not call a model")):
            for tag, commands, opts in invalid_cases:
                with self.subTest(invalid=tag):
                    sha, selection = self._build_preview_case(tag, commands, **opts)
                    with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}):
                        code, out = self.hub.merge_review(sha, "--preview-policy")
                    self.assertEqual((code, out.get("error")), (2, "invalid_merge_comparison"), f"{tag}: {out}")
                    self.assertNotIn("merge_comparison", out)
                    self.assertNotIn("comparison_sha256", json.dumps(out))
                    self.assertFalse(self.hub.test_marker.exists())

            valid_cases = [
                ("v1-56", [cmd56_experiments, cmd56_assessment], {"names": ("experiments", "assessment"), "version": 1, "image": image56, "script": script56}),
                ("v2-56", [cmd56_experiments, cmd56_assessment], {"names": ("experiments", "assessment"), "version": 2, "purposes": ("unittest", "git-stdin"), "image": image56, "script": script56}),
                ("v2-script", [unit_ok, script_ok], {"version": 2, "purposes": ("unittest", "script")}),
                ("v1-stdin-i", [unit_ok, stdin_ok], {"version": 1}),
                ("v1-stdin-interactive", [unit_ok, stdin_interactive], {"version": 1}),
                ("v2-stdin-i", [unit_ok, stdin_ok], {"version": 2, "purposes": ("unittest", "git-stdin")}),
                ("v2-stdin-interactive", [unit_ok, stdin_interactive], {"version": 2, "purposes": ("unittest", "git-stdin")}),
                ("v1-relative", [unit_compat, f"docker run {IMAGE} ./runner/check.py"], {"version": 1}),
            ]
            for tag, commands, opts in valid_cases:
                with self.subTest(valid=tag):
                    sha, selection = self._build_preview_case(tag, commands, **opts)
                    with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}):
                        code, out = self.hub.merge_review(sha, "--preview-policy")
                    self.assertEqual(code, 0, f"{tag}: {out}")
                    self.assertIn("comparison_sha256", out["merge_candidate"])

        # Full run on #56 v2 preserves purpose in gate_summary and reviewer prompts.
        sha56, sel56 = self._build_preview_case(
            "v2-56-full", [cmd56_experiments, cmd56_assessment],
            names=("experiments", "assessment"), version=2,
            purposes=("unittest", "git-stdin"), image=image56, script=script56,
        )
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(sel56)}), \
             patch.object(verifiers, "_run_fresh_verifier_cli", wraps=verifiers._run_fresh_verifier_cli) as cli:
            code, result = self.hub.run_deep_review(sha56)
        self.assertEqual(code, 0, result)
        controls = result["gate_summary"]["checks"]["merge_comparison"]["controls"]
        self.assertEqual([(c["name"], c["purpose"]) for c in controls], [
            ("experiments", "unittest"),
            ("assessment", "git-stdin"),
        ])
        self.assertEqual(len(cli.call_args_list), 3)
        for call in cli.call_args_list:
            prompt = call.args[4]
            self.assertIn("공식 병합 시험(verification)과 별도로 실행한 대조 실험", prompt)
            self.assertIn("experiments(목적=unittest)", prompt)
            self.assertIn("assessment(목적=git-stdin)", prompt)
