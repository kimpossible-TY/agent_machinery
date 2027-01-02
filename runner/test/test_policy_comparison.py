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
from omb_runner import test_evidence, verification_policy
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
                "--catalog", str(self.hub.state.parent / "catalog.json"),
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

        def docs_only(ctx):
            # Both the saved plan and its gate now agree on a fictitious docs-only diff.
            ctx["verification_plan"] = verification_policy.build_plan(
                ctx["verification_policy"], stage="merge", changed_paths=["docs/fake.md"],
                review_base=self.hub.base_sha,
            )
            ctx["verification_specs"] = []
            ctx["verification_results"] = {}
            ctx["gate_summary"]["checks"]["verifying"] = {}

        def one_path(ctx):
            for rows in (ctx["verification_results"], ctx["gate_summary"]["checks"]["verifying"]):
                rows["code-reviewer"]["evidence"] = [".omb-runner.json: reviewed the policy"]

        mutations = [
            ("fictitious_docs", docs_only), ("lost_path", one_path),
            ("integer_specs", lambda ctx: ctx.update(verification_specs=17)),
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
                            review_code, reviewed = self.hub.merge_review(self.sha, "--catalog", str(self.hub.state.parent / "catalog.json"))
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
            before_code, before = self.hub.merge_review(self.sha, "--catalog", str(self.hub.state.parent / "catalog.json"))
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
                        code, reused = self.hub.merge_review(self.sha, "--catalog", str(self.hub.state.parent / "catalog.json"))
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

    def _build_unittest_policy_case(self, tag, test_command):
        h = self.hub
        reference = self.packet["contract"]["reference_sha"]
        script = "runner/check.py"
        h.git("switch", "-q", "-c", f"ut-base-{tag}", h.base_sha)
        base_profile = h.profile()
        base_profile["verification_policy"]["stages"]["merge"]["test_commands"] = [test_command]
        base = h.commit(".omb-runner.json", json.dumps(base_profile))
        h.git("switch", "-q", "-c", f"ut-cand-{tag}", base)
        h.commit(script, "raise ValueError('not for direct execution')")
        h.commit(
            "test_smoke.py",
            "import unittest\nclass Smoke(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1, 1)\n",
        )
        commands = [f"docker run {IMAGE} unit", f"docker run {IMAGE} {script}"]
        cand_profile = deepcopy(base_profile)
        cand_profile["verification_policy"]["stages"]["merge"]["test_commands"] = commands
        head = h.commit(".omb-runner.json", json.dumps(cand_profile))
        combined = h.git("merge-tree", "--write-tree", head, reference)
        h.git("switch", "-q", "-c", f"ut-main-{tag}", base)
        h.git("merge", "-q", "--no-ff", "--no-edit", head)
        sha = h.git("rev-parse", "HEAD")
        contract = dict(
            version=1, base_sha=base, reference_sha=reference, image=IMAGE, script=script,
            script_sha256=digest((h.repo / script).read_text()), controls=[], review_topics=["stale logs"],
        )
        packet = dict(
            contract=contract, head_sha=head, combined_tree=combined,
            profile_sha256=digest(json.dumps(cand_profile)), results=[],
        )
        for index, (command, log) in enumerate(zip(commands, [PASS, FAIL])):
            pinned = log.replace("0.4s", "0s").replace("0.2s", "0s")
            contract["controls"].append(dict(
                name=("positive", "negative")[index], tests=1, failures=index,
                command_sha256=digest(command), transcript_sha256=digest(pinned),
            ))
            packet["results"].append(dict(
                log=log, log_sha256=digest(log), exit_code=index,
                command_sha256=digest(command), timed_out=False,
            ))
        path = self.path.parent / (head + ".json")
        path.write_text(json.dumps(packet))
        path.chmod(0o600)
        selection = {
            str(h.repo.resolve()): dict(
                directory=str(self.path.parent),
                contract_sha256=integrations.canonical_digest(contract),
            )
        }
        return base, sha, path, packet, selection

    def test_done_completion_validates_preflight_fingerprint_log_path_and_test_logs(self):
        cfg = self._config()
        ut_cmd = "python3 -B -m unittest test_smoke.py -v"
        base, sha, _path, _packet, selection = self._build_unittest_policy_case("done-ut", ut_cmd)
        catalog = self.hub.state.parent / "catalog-ut.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "test-premium-model",
            "effort": "high", "environment": "local", "quota_group": "test-premium",
            "availability": "available",
        }]}), encoding="utf-8")
        changed = fixtures.collect_changed_paths(self.hub.repo, base, sha, merge=True)
        default_evidence = [f"{p}: verified" for p in changed]

        def fake_cli(_request, _config):
            return fixtures.CliResult(
                status="ok", exit_code=0, session_id=None,
                stdout_log_path=None, stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": sha, "evidence": default_evidence,
                    "unverified_items": [], "next_action": None,
                },
            )

        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}), \
             patch.object(verifiers, "run_cli", side_effect=fake_cli):
            code, ut_done = self.hub.merge_review(sha, "--catalog", str(catalog), base=base)
        self.assertEqual(code, 0, ut_done)
        run_id = ut_done["run_id"]
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}):
            self.assertEqual(self.hub.runner("resume", "--run-id", run_id)[1]["state"], "DONE")
            cached_code, cached = self.hub.merge_review(sha, "--catalog", str(catalog), base=base)
        self.assertEqual((cached_code, cached["run_id"]), (0, run_id))

        def mutate_both(fn):
            def apply(ctx):
                for row in (ctx["gate_summary"]["checks"]["verification"][0], ctx["verification_preflight"]["results"][0]):
                    fn(row)
            return apply

        mutations = [
            ("missing_fingerprint", lambda ctx: ctx["verification_preflight"].pop("fingerprint", None)),
            ("bad_fingerprint", lambda ctx: ctx["verification_preflight"].__setitem__("fingerprint", "bad")),
            ("preflight_dirty", lambda ctx: ctx["verification_preflight"].__setitem__("dirty", True)),
            ("missing_log_path_both", mutate_both(lambda r: r.pop("log_path", None))),
            ("empty_log_path_both", mutate_both(lambda r: r.__setitem__("log_path", "   "))),
            ("bool_exit_code_both", mutate_both(lambda r: r.__setitem__("exit_code", False))),
            ("timed_out_both", mutate_both(lambda r: r.__setitem__("timed_out", True))),
            ("missing_test_log_both", mutate_both(lambda r: r.pop("test_log", None))),
            ("unverified_test_log_both", mutate_both(lambda r: r["test_log"]["result"].__setitem__("test_status", "unverified"))),
            ("check_failed_status_both", mutate_both(lambda r: r["test_log"].__setitem__("status", "check_failed"))),
            ("zero_tests_both", mutate_both(lambda r: r["test_log"]["result"].__setitem__("tests", 0))),
            ("skip_only_both", mutate_both(lambda r: r["test_log"]["result"].__setitem__("counts", {"skipped": 1}))),
            ("nonzero_failure_count_both", mutate_both(lambda r: r["test_log"]["result"].__setitem__("counts", {"failures": 1}))),
            ("nonzero_error_count_both", mutate_both(lambda r: r["test_log"]["result"].__setitem__("counts", {"errors": 1}))),
            ("wrong_format_both", mutate_both(lambda r: r["test_log"]["result"].__setitem__("format", "vitest"))),
            ("wrong_file_both", mutate_both(lambda r: r["test_log"]["result"].__setitem__("file", "/other.log"))),
            ("unexpected_paths_nonempty", lambda ctx: ctx["gate_summary"]["checks"]["repo_status"].__setitem__("unexpected_paths", ["x.py"])),
        ]
        with closing(store.connect(cfg.db_path)) as conn:
            original = store.load_run(conn, run_id)
        for name, mutate in mutations:
            with self.subTest(mutation=name):
                corrupted = deepcopy(original)
                mutate(corrupted["context"])
                with closing(store.connect(cfg.db_path)) as conn:
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET context_json=? WHERE run_id=?",
                            (json.dumps(corrupted["context"], ensure_ascii=False), run_id),
                        )
                try:
                    with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}), \
                         patch.object(verifiers, "run_cli", side_effect=AssertionError("must not call model")):
                        with self.assertRaises(merge_comparison.RunnerError):
                            merge_comparison.recheck(cfg, corrupted)
                        r_code, r_out = self.hub.runner("resume", "--run-id", run_id)
                        c_code, c_out = self.hub.merge_review(sha, "--catalog", str(catalog), base=base)
                    self.assertEqual(r_code, 2, r_out)
                    self.assertEqual(r_out.get("error"), "stale_merge_review")
                    self.assertEqual(c_code, 2, c_out)
                    self.assertEqual(c_out.get("error"), "stale_merge_review")
                finally:
                    with closing(store.connect(cfg.db_path)) as conn:
                        with store.transaction(conn):
                            conn.execute(
                                "UPDATE runs SET context_json=? WHERE run_id=?",
                                (json.dumps(original["context"], ensure_ascii=False), run_id),
                            )

    def test_finder_one_pass_then_comparison_loss_recovers_only_for_clean_runner_summary(self):
        cfg = self._config()
        h = self.hub
        catalog = h.state.parent / "catalog-f2.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "test-premium-model",
            "effort": "high", "environment": "local", "quota_group": "test-premium",
            "availability": "available",
        }]}), encoding="utf-8")
        changed = fixtures.collect_changed_paths(h.repo, h.base_sha, self.sha, merge=True)
        default_evidence = [f"{p}: verified callers and tests" for p in changed]
        calls = {"n": 0}
        saved_packet = self.path.read_bytes()

        def ok_res():
            return fixtures.CliResult(
                status="ok", exit_code=0, session_id=None,
                stdout_log_path=None, stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": self.sha, "evidence": default_evidence,
                    "unverified_items": [], "next_action": None,
                },
            )

        # Case A: Finder 1 passes, then comparison material disappears during Finder 2 quota pause -> resume blocks.
        def quota_on_finder2(_request, _config):
            calls["n"] += 1
            if calls["n"] == 2:
                return fixtures.CliResult(
                    status="quota_429", exit_code=1, session_id=None,
                    stdout_log_path=None, stderr_log_path=None, error_detail="429", retry_after_sec=60,
                    structured_output=None,
                )
            return ok_res()

        with patch.object(verifiers, "run_cli", side_effect=quota_on_finder2):
            code, paused = h.merge_review(self.sha, "--catalog", str(catalog))
        self.assertEqual(code, 10, paused)
        self.assertEqual(paused["state"], "PAUSED_QUOTA")
        old_id = paused["run_id"]
        with closing(store.connect(cfg.db_path)) as conn:
            with store.transaction(conn):
                conn.execute("UPDATE runs SET resume_after=? WHERE run_id=?", (int(time.time()) - 5, old_id))
        self.path.unlink()
        due_code, due = h.runner("resume", "--due")
        self.assertEqual(due_code, 0, due)
        self.assertEqual(due["runs"][0]["state"], "BLOCKED")
        with closing(store.connect(cfg.db_path)) as conn:
            blocked_run = store.load_run(conn, old_id)
        marker = blocked_run["context"]["merge_comparison_block"]
        self.assertEqual(marker["preserved_incomplete_roles"], ["code-reviewer"])
        vr = blocked_run["context"]["verification_results"]["code-reviewer"]
        self.assertEqual(vr["verdict"], "unverified")
        self.assertEqual(vr["incomplete_reason"], "invalid_merge_comparison")

        # Restore exact original material.
        self.path.write_bytes(saved_packet)
        self.path.chmod(0o600)

        # Negative cases must NOT open a retry!
        negatives = ("finder_finding", "finder_unverified", "finder_bad_evidence", "missing_marker_role", "extra_unverified", "forged_text")
        for label in negatives:
            with self.subTest(negative=label):
                tampered = deepcopy(blocked_run["context"])
                f1 = tampered["verifier_substeps"]["code-reviewer"]["finders"]["finder1"]
                if label == "finder_finding":
                    f1["findings"] = ["SHOULD_FIX: real defect"]
                elif label == "finder_unverified":
                    f1["unverified_items"] = ["could not verify"]
                elif label == "finder_bad_evidence":
                    f1["evidence"] = ["only-one.py: partial"]
                elif label == "missing_marker_role":
                    tampered["merge_comparison_block"]["preserved_incomplete_roles"] = []
                elif label == "extra_unverified":
                    tampered["verification_results"]["code-reviewer"]["unverified_items"].append("extra")
                else:
                    tampered["verification_results"]["code-reviewer"].pop("incomplete_reason", None)
                with closing(store.connect(cfg.db_path)) as conn:
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET context_json=? WHERE run_id=?",
                            (json.dumps(tampered, ensure_ascii=False), old_id),
                        )
                    before = conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0]
                try:
                    with patch.object(verifiers, "run_cli", side_effect=AssertionError("must not retry")):
                        c, out = h.merge_review(self.sha, "--catalog", str(catalog))
                    self.assertEqual((c, out["run_id"], out["state"]), (1, old_id, "BLOCKED"))
                    with closing(store.connect(cfg.db_path)) as conn:
                        after = conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0]
                    self.assertEqual(after, before)
                finally:
                    with closing(store.connect(cfg.db_path)) as conn:
                        with store.transaction(conn):
                            conn.execute(
                                "UPDATE runs SET context_json=? WHERE run_id=?",
                                (json.dumps(blocked_run["context"], ensure_ascii=False), old_id),
                            )

        # Positive recovery: converges to one new run and preserves old history.
        with patch.object(verifiers, "run_cli", side_effect=lambda _req, _cfg: ok_res()):
            code, retried = h.merge_review(self.sha, "--catalog", str(catalog))
        self.assertEqual(code, 0, retried)
        self.assertEqual(retried["state"], "DONE")
        self.assertNotEqual(retried["run_id"], old_id)
        with closing(store.connect(cfg.db_path)) as conn:
            self.assertEqual(store.load_run(conn, old_id)["state"], "BLOCKED")
            self.assertEqual(store.load_run(conn, retried["run_id"])["context"]["retry_of_comparison_run"], old_id)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0], 2)

        # Case B: Direct review in active VERIFYING — Finder 1 has already passed,
        # then comparison material disappears before the next VERIFYING step runs.
        sha_b, sel_b = self._build_preview_case("f1-direct", [f"docker run {IMAGE} unit", f"docker run {IMAGE} runner/check.py"])
        head_b = h.git("rev-parse", f"{sha_b}^2")
        path_b = self.path.parent / (head_b + ".json")
        saved_b = path_b.read_bytes()
        changed_b = fixtures.collect_changed_paths(h.repo, h.base_sha, sha_b, merge=True)
        ev_b = [f"{p}: verified" for p in changed_b]

        def ok_b():
            return fixtures.CliResult(
                status="ok", exit_code=0, session_id=None,
                stdout_log_path=None, stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": sha_b, "evidence": ev_b,
                    "unverified_items": [], "next_action": None,
                },
            )

        calls_b = {"n": 0}

        def finder1_then_quota(_request, _config):
            calls_b["n"] += 1
            if calls_b["n"] == 2:
                return fixtures.CliResult(
                    status="quota_429", exit_code=1, session_id=None,
                    stdout_log_path=None, stderr_log_path=None, error_detail="429", retry_after_sec=60,
                    structured_output=None,
                )
            return ok_b()

        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(sel_b)}), \
             patch.object(verifiers, "run_cli", side_effect=finder1_then_quota):
            code_bp, paused_b = h.merge_review(sha_b, "--catalog", str(catalog))
        self.assertEqual((code_bp, paused_b["state"]), (10, "PAUSED_QUOTA"))
        old_b_id = paused_b["run_id"]
        with closing(store.connect(cfg.db_path)) as conn:
            pb_row = store.load_run(conn, old_b_id)
            pb_ctx = deepcopy(pb_row["context"])
            pb_ctx["paused_from_state"] = None
            store.commit_step(
                conn, old_b_id, next_state="VERIFYING", reason="direct_verify_resume",
                context=pb_ctx, pause_reason=None, resume_after=None, now=int(time.time()),
            )
            path_b.unlink()
            with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(sel_b)}):
                blocked_b = state_machine.drive(conn, cfg, old_b_id, now_fn=time.time)
            row_b = store.load_run(conn, old_b_id)
        self.assertEqual(blocked_b["state"], "BLOCKED")
        self.assertEqual(row_b["context"]["merge_comparison_block"]["from_state"], "VERIFYING")
        self.assertEqual(row_b["context"]["merge_comparison_block"]["preserved_incomplete_roles"], ["code-reviewer"])
        self.assertEqual(
            row_b["context"]["verification_results"]["code-reviewer"]["incomplete_reason"],
            "invalid_merge_comparison",
        )
        path_b.write_bytes(saved_b)
        path_b.chmod(0o600)
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(sel_b)}), \
             patch.object(verifiers, "run_cli", side_effect=lambda _r, _c: ok_b()):
            code_b2, retried_b = h.merge_review(sha_b, "--catalog", str(catalog))
        self.assertEqual((code_b2, retried_b["state"]), (0, "DONE"))
        self.assertNotEqual(retried_b["run_id"], old_b_id)
        with closing(store.connect(cfg.db_path)) as conn:
            self.assertEqual(store.load_run(conn, retried_b["run_id"])["context"]["retry_of_comparison_run"], old_b_id)

    def test_corrupted_stored_comparison_summary_blocks_retry_even_with_intact_file(self):
        cfg = self._config()
        code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, first)
        old_id = first["run_id"]
        for field, bad_val in (
            ("packet_sha256", "0" * 64),
            ("policy_sha256", "0" * 64),
            ("plan_sha256", "0" * 64),
            ("head_sha", "0" * 40),
        ):
            with self.subTest(corrupt_field=field):
                self._make_due_quota(old_id)
                with closing(store.connect(cfg.db_path)) as conn:
                    orig = store.load_run(conn, old_id)
                    corrupt_ctx = deepcopy(orig["context"])
                    corrupt_ctx["merge_comparison"][field] = bad_val
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET context_json=? WHERE run_id=?",
                            (json.dumps(corrupt_ctx, ensure_ascii=False), old_id),
                        )
                # External file on disk is completely intact!
                due_code, due = self.hub.runner("resume", "--due")
                self.assertEqual(due_code, 0, due)
                self.assertEqual(due["runs"][0]["state"], "BLOCKED")
                with closing(store.connect(cfg.db_path)) as conn:
                    blocked = store.load_run(conn, old_id)
                    before = conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0]
                self.assertTrue(blocked["context"]["merge_comparison_block"]["stored_corrupt"])
                with patch.object(verifiers, "run_cli", side_effect=AssertionError("corrupt record must not retry")):
                    rev_code, rev_out = self.hub.merge_review(self.sha, "--catalog", str(self.hub.state.parent / "catalog.json"))
                self.assertEqual(rev_code, 2, rev_out)
                self.assertEqual(rev_out.get("error"), "stale_merge_comparison")
                with closing(store.connect(cfg.db_path)) as conn:
                    after = conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0]
                    self.assertEqual(after, before)
                    # Also verify a legacy marker lacking stored_corrupt is still rejected.
                    legacy_ctx = deepcopy(blocked["context"])
                    legacy_ctx["merge_comparison_block"].pop("stored_corrupt", None)
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET context_json=? WHERE run_id=?",
                            (json.dumps(legacy_ctx, ensure_ascii=False), old_id),
                        )
                with patch.object(verifiers, "run_cli", side_effect=AssertionError("legacy corrupt record must not retry")):
                    rev_code2, rev_out2 = self.hub.merge_review(self.sha, "--catalog", str(self.hub.state.parent / "catalog.json"))
                self.assertEqual(rev_code2, 2, rev_out2)
                self.assertEqual(rev_out2.get("error"), "stale_merge_comparison")
                with closing(store.connect(cfg.db_path)) as conn:
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0],
                        before,
                    )
                    # Restore original clean summary for the next subtest.
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET context_json=? WHERE run_id=?",
                            (json.dumps(orig["context"], ensure_ascii=False), old_id),
                        )

    def test_final_done_recheck_failure_restored_before_block_keeps_first_cause_and_marker(self):
        cfg = self._config()
        real_recheck = merge_comparison.recheck
        state = {"gating": False, "final_calls": 0}
        orig_gating = state_machine.HANDLERS["GATING"]
        saved = self.path.read_bytes()

        def gating(conn, config, run, now_fn):
            state["gating"] = True
            try:
                return orig_gating(conn, config, run, now_fn)
            finally:
                state["gating"] = False

        def flaky_recheck(config, run, repo_root=None):
            if state["gating"] and run.get("state") == "DONE":
                state["final_calls"] += 1
                if state["final_calls"] == 1:
                    # Restore before returning from the exception so any second
                    # recheck inside exception handling would falsely succeed.
                    self.path.unlink()
                    try:
                        return real_recheck(config, run, repo_root=repo_root)
                    finally:
                        self.path.write_bytes(saved)
                        self.path.chmod(0o600)
            return real_recheck(config, run, repo_root=repo_root)

        with patch.dict(state_machine.HANDLERS, GATING=gating), \
             patch.object(merge_comparison, "recheck", side_effect=flaky_recheck):
            code, blocked = self.hub.run_deep_review(self.sha, check_reuse=False)
        self.assertEqual((code, blocked["state"]), (1, "BLOCKED"))
        self.assertEqual(state["final_calls"], 1)
        self.assertFalse((blocked.get("gate_summary") or {}).get("passed"))
        with closing(store.connect(cfg.db_path)) as conn:
            row = store.load_run(conn, blocked["run_id"])
            events = store.list_transition_events(conn, blocked["run_id"])
        self.assertEqual(events[-1]["reason"], "invalid_merge_comparison")
        self.assertEqual(row["context"]["merge_comparison_block"]["reason"], "invalid_merge_comparison")
        self.assertEqual(row["context"]["merge_comparison_block"]["from_state"], "GATING")

        # Subsequent review sees exact restored original and converges to one new DONE run.
        code2, retried = self.hub.run_deep_review(self.sha, check_reuse=False)
        self.assertEqual((code2, retried["state"]), (0, "DONE"))
        self.assertNotEqual(retried["run_id"], blocked["run_id"])
        with closing(store.connect(cfg.db_path)) as conn:
            self.assertEqual(store.load_run(conn, retried["run_id"])["context"]["retry_of_comparison_run"], blocked["run_id"])

    def test_resume_due_skips_stale_snapshot_after_concurrent_block_cancel_or_advance(self):
        cfg = self._config()
        code, first = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, first)
        old_id = first["run_id"]
        now = int(time.time())
        real_list = store.list_due_quota_runs

        for outcome in ("BLOCKED", "CANCELLED", "EXECUTING"):
            with self.subTest(other_wins_with=outcome):
                self._make_due_quota(old_id)
                second_id = f"due-second-{outcome.lower()}"
                self._add_malformed_due_run(second_id)
                self.path.unlink()
                raced = {"done": False}

                def racing_list(conn, *, now):
                    rows = real_list(conn, now=now)
                    if not raced["done"]:
                        raced["done"] = True
                        with closing(store.connect(cfg.db_path)) as other:
                            r = store.load_run(other, old_id)
                            store.commit_step(
                                other, old_id, next_state=outcome, reason="concurrent_win",
                                context=dict(r["context"]), pause_reason=None, resume_after=None, now=now,
                            )
                    return rows

                try:
                    with patch.object(store, "list_due_quota_runs", side_effect=racing_list):
                        due_code, due = self.hub.runner("resume", "--due")
                    self.assertEqual(due_code, 0, due)
                    by_id = {r["run_id"]: r for r in due["runs"]}
                    self.assertEqual(by_id[old_id]["state"], outcome)
                    self.assertEqual(by_id[second_id]["state"], "BLOCKED")
                    if outcome == "BLOCKED":
                        # Explicit resume keeps full comparison revalidation!
                        exp_code, exp_out = self.hub.runner("resume", "--run-id", old_id)
                        self.assertEqual((exp_code, exp_out.get("error")), (2, "invalid_merge_comparison"))
                finally:
                    self.path.write_text(json.dumps(self.packet))
                    self.path.chmod(0o600)

        # Unrelated storage errors still propagate out of resume_run.
        self._make_due_quota(old_id)
        with closing(store.connect(cfg.db_path)) as conn, \
             patch.object(store, "load_run", side_effect=store.StoreError("disk_io_error")):
            with self.assertRaises(store.StoreError):
                state_machine.resume_run(conn, cfg, old_id, expected_run={"run_id": old_id}, now_fn=lambda: now)

    def test_resume_run_cancel_race_and_single_drive_entry(self):
        cfg = self._config()
        now = int(time.time())
        ctx = {
            "paused_from_state": "EXECUTING",
            "task_snapshot": {"task_id": "t", "write_paths": ["a.py", "b.py"], "resources": []},
        }
        with closing(store.connect(cfg.db_path)) as conn:
            for rid in ("cancel-mid-resume", "double-resume"):
                store.create_run(
                    conn, run_id=rid, plan_id="p", task_id=rid,
                    repo_root=str(self.hub.repo), base_sha=self.hub.base_sha,
                    context=dict(ctx), authorized=True, max_retries=0, now=now - 10,
                )
                store.commit_step(
                    conn, rid, next_state="PAUSED_QUOTA", reason="429",
                    context=dict(ctx), pause_reason="quota_429", resume_after=now - 1, now=now - 10,
                )

            # Cancel between load_run and resume_with_leases leaves zero leases and skips drive.
            real_rwl = store.resume_with_leases

            def cancel_then_rwl(c, run_id, **kwargs):
                if run_id == "cancel-mid-resume":
                    with closing(store.connect(cfg.db_path)) as other:
                        r = store.load_run(other, run_id)
                        store.commit_step(
                            other, run_id, next_state="CANCELLED", reason="cancel_won",
                            context=dict(r["context"]), pause_reason=None, resume_after=None, now=now,
                        )
                return real_rwl(c, run_id, **kwargs)

            with patch.object(store, "resume_with_leases", side_effect=cancel_then_rwl), \
                 patch.object(state_machine, "drive", side_effect=AssertionError("must not enter drive")):
                out = state_machine.resume_run(conn, cfg, "cancel-mid-resume", now_fn=lambda: now)
            self.assertEqual(out["state"], "CANCELLED")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM resource_leases WHERE run_id='cancel-mid-resume'").fetchone()[0], 0)

            # Competitor transitions to EXECUTING first -> losing caller must NOT enter drive.
            def other_resumes_first(c, run_id, **kwargs):
                if run_id == "double-resume":
                    with closing(store.connect(cfg.db_path)) as other:
                        r = store.load_run(other, run_id)
                        store.commit_step(
                            other, run_id, next_state="EXECUTING", reason="competitor_won",
                            context=dict(r["context"]), pause_reason=None, resume_after=None, now=now,
                        )
                return real_rwl(c, run_id, **kwargs)

            with patch.object(store, "resume_with_leases", side_effect=other_resumes_first), \
                 patch.object(state_machine, "drive", side_effect=AssertionError("loser must not enter drive")):
                out2 = state_machine.resume_run(conn, cfg, "double-resume", now_fn=lambda: now)
            self.assertEqual(out2["state"], "EXECUTING")

    def test_official_preflight_failure_takes_precedence_over_comparison_loss(self):
        cfg = self._config()
        base, sha, path, _packet, selection = self._build_unittest_policy_case("pf-fail", "exit 7")
        orig_gating = state_machine.HANDLERS["GATING"]
        saved = path.read_bytes()
        removed = {"done": False}

        def drop_on_gating(conn, config, run, now_fn):
            if not removed["done"] and path.exists():
                path.unlink()
                removed["done"] = True
            return orig_gating(conn, config, run, now_fn)

        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}), \
             patch.dict(state_machine.HANDLERS, GATING=drop_on_gating), \
             patch.object(verifiers, "run_cli", side_effect=AssertionError("preflight failure must not call model")):
            code, blocked = self.hub.merge_review(sha, base=base)
        self.assertEqual((code, blocked["state"]), (1, "BLOCKED"))
        self.assertTrue(removed["done"])
        gate = blocked["gate_summary"]
        self.assertFalse(gate["passed"])
        gates_failed = [f["gate"] for f in gate["failures"]]
        self.assertIn("verification", gates_failed)
        self.assertIn("merge_comparison", gates_failed)
        self.assertEqual(gate["checks"]["merge_comparison_error"], "invalid_merge_comparison")
        self.assertNotIn("merge_comparison", gate["checks"])
        with closing(store.connect(cfg.db_path)) as conn:
            row = store.load_run(conn, blocked["run_id"])
            self.assertIsNone(row["context"].get("merge_comparison_block"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0], 1)

        # Restoring material must NOT open a new review or re-run tests/models.
        path.write_bytes(saved)
        path.chmod(0o600)
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(selection)}), \
             patch.object(state_machine, "_run_plan_commands", side_effect=AssertionError("must not rerun tests")), \
             patch.object(verifiers, "run_cli", side_effect=AssertionError("must not call model")):
            code2, reused = self.hub.merge_review(sha, base=base)
        self.assertEqual((code2, reused["run_id"], reused["state"]), (1, blocked["run_id"], "BLOCKED"))
        with closing(store.connect(cfg.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'merge-%'").fetchone()[0], 1)
            # Legacy defensive check: even if merge_comparison_block is set alongside
            # saved preflight failures, retry must stay closed.
            legacy_ctx = deepcopy(row["context"])
            legacy_ctx["gate_summary"] = None
            legacy_ctx["merge_comparison_block"] = {
                "reason": "invalid_merge_comparison", "from_state": "GATING",
                "base_sha": base, "candidate_sha": sha, "stored_corrupt": False,
                "preserved_incomplete_roles": [],
            }
            self.assertFalse(state_machine._is_retryable_comparison_merge(conn, {**row, "context": legacy_ctx}))

    def test_same_sha_changed_packet_preserves_findings_and_cannot_reuse_old_success(self):
        code, passed = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0, passed)
        original = self.path.read_bytes()
        revised = deepcopy(self.packet)
        revised["results"][0]["log"] = PASS.replace("0.4s", "0.8s")
        revised["results"][0]["log_sha256"] = digest(revised["results"][0]["log"])
        self.write(revised)
        code, failed = self.hub.run_deep_review(
            self.sha, lambda role: dict(verdict="fail", findings=["BLOCKER: missing output contract"]),
        )
        self.assertEqual((code, failed["state"]), (1, "BLOCKED"))
        self.assertNotEqual(passed["run_id"], failed["run_id"])
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("bypassed stored finding")):
            for packet in (original, self.path.read_bytes() + b"\n"):
                self.path.write_bytes(packet)
                code, refused = self.hub.merge_review(self.sha, "--catalog", str(self.hub.state.parent / "catalog.json"))
                self.assertNotEqual(code, 0, refused)
                self.assertIn(failed["run_id"], refused.get("error", ""))
        with closing(store.connect(self._config().db_path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM runs").fetchone()[0], 2)
            row = store.load_run(conn, failed["run_id"])
            self.assertTrue(row["context"]["verification_results"]["code-reviewer"]["findings"])

    def test_completed_invariants_are_required_on_both_copies(self):
        hub = self.hub
        hub.git("switch", "-q", "main")
        profile = hub.profile()
        profile["invariant_rules"] = [dict(name="source-check", when_paths=["src/**"],
                                             commands=["printf invariant"], enforcement="block")]
        hub.base_sha = hub.commit(".omb-runner.json", json.dumps(profile))
        hub.git("switch", "-q", "-c", "guarded")
        sha = hub.commit("src/data.py", "x = 1")
        with patch.dict(os.environ, {merge_comparison.VARIABLE: "{}"}):
            code, good = hub.run_deep_review(sha)
            self.assertEqual(code, 0, good)
        with closing(store.connect(self._config().db_path)) as conn:
            row = store.load_run(conn, good["run_id"])
        for update in (lambda items: items.clear(), lambda items: items[0].update(command="true"),
                       lambda items: items[0].update(exit_code=1), lambda items: items[0].update(timed_out=True)):
            bad = deepcopy(row)
            ctx = bad["context"]
            update(ctx["verification_preflight"]["invariant_results"])
            update(ctx["gate_summary"]["checks"]["repo_invariants"])
            with self.assertRaisesRegex(state_machine.RunnerError, "stale_merge_review"):
                merge_comparison.recheck(self._config(), bad)

    def test_completed_totals_match_common_for_vitest_files_todos_and_node_passes(self):
        for fmt, counts, valid in (
            ("vitest", {"passed": 1}, True), ("vitest", {"passed": 1, "files_failed": 1}, False),
            ("vitest", {"todo": 1}, False), ("vitest", {"passed": 1, "todo": 1}, False),
            ("node-test", {"pass": 1}, True), ("node-test", {"suites": 1, "fail": 0}, False),
            ("node-test", {"pass": True}, False), ("node-test", {"pass": 1, "cancelled": 1}, False),
            ("vitest", {"passed": 2}, False), ("node-test", {"pass": 2}, False),
        ):
            stats = dict(format=fmt, exit_code=0, tests=1, counts=counts, test_status="passed", file=str(self.path))
            self.assertIs(test_evidence.passing_totals(stats, fmt), valid)
            row = dict(test_log=dict(status="ok", result=stats))
            if valid:
                merge_comparison._valid_test_log(row, fmt, str(self.path), self.fail)
            else:
                with self.assertRaises(AssertionError):
                    merge_comparison._valid_test_log(row, fmt, str(self.path), self.fail)

    def test_size_is_checked_before_reading_either_candidate_blob(self):
        read = merge_comparison._git
        for path in (".omb-runner.json", self.packet["contract"]["script"]):
            def bounded(repo, *args, **kw):
                if args[:2] == ("cat-file", "-s"):
                    return str(merge_comparison._LIMIT + 1).encode()
                if args[:2] == ("cat-file", "blob"):
                    self.fail("read over-limit blob")
                return read(repo, *args, **kw)
            with patch.object(merge_comparison, "_git", side_effect=bounded), self.assertRaises(ValueError):
                merge_comparison._regular_blob(self.hub.repo, self.head, path)

    def test_checkout_changed_inside_completion_recheck_cannot_be_done(self):
        check = merge_comparison.recheck
        changed = []
        def mutate(config, run, repo_root=None):
            check(config, run, repo_root)
            if run["state"] == "DONE":
                (self.hub.repo / "post-check").write_text("dirty")
                changed.append(True)
        with patch.object(merge_comparison, "recheck", side_effect=mutate):
            code, output = self.hub.run_deep_review(self.sha, check_reuse=False)
        self.assertEqual(changed, [True])
        self.assertEqual((code, output["state"]), (1, "BLOCKED"))
        self.assertFalse((output.get("gate_summary") or {}).get("passed"))

    def test_late_comparison_block_does_not_overwrite_the_winning_report(self):
        cfg = self._config()
        code, done = self.hub.run_deep_review(self.sha)
        self.assertEqual(code, 0)
        rid = done["run_id"]
        with closing(store.connect(cfg.db_path)) as conn:
            winner = store.load_run(conn, rid)
            full = winner["context"]
            reports = list((cfg.state_dir / "runs" / rid / "reports").rglob("code-review-deep.md"))
            self.assertTrue(reports)
            hashes = {p: integrations.sha256_file(p) for p in reports}
            early = deepcopy(full)
            early["verification_results"] = {}
            early["gate_summary"] = None
            role = "code-reviewer"
            prior = early["verifier_substeps"].setdefault(role, {})
            prior.update(finders={"finder1": full["verification_results"][role]})
            with store.transaction(conn):
                conn.execute("UPDATE runs SET state='VERIFYING', context_json=? WHERE run_id=?",
                             (json.dumps(early), rid))
            snapshot = store.load_run(conn, rid)
            preserve = state_machine.preserve_exhausted_deep_reviews
            def win_then_block(*args, **kw):
                with closing(store.connect(cfg.db_path)) as other, store.transaction(other):
                    other.execute("UPDATE runs SET state='DONE', context_json=? WHERE run_id=?",
                                  (json.dumps(full), rid))
                preserve(*args, **kw)
            with patch.object(state_machine, "preserve_exhausted_deep_reviews", side_effect=win_then_block):
                final = state_machine._record_merge_comparison_block(
                    conn, cfg, snapshot, early, int(time.time()), "invalid_merge_comparison",
                )
            self.assertEqual(final["state"], "DONE")
            self.assertEqual(final["context"], full)
            self.assertEqual(hashes, {p: integrations.sha256_file(p) for p in reports})

    def test_approved_spec_pause_is_not_a_failed_gate_when_only_controls_disappear(self):
        # Isolate the site's protected path choice; use the actual grant and ledger.
        protected = dict(self.hub.profile(), protected_spec_paths=[".omb-runner.json"])
        cfg = self._config()
        with patch.object(state_machine.spec_successors, "guard_profile", return_value=protected):
            code, paused = self.hub.run_deep_review(self.sha, check_reuse=False)
            self.assertEqual((code, paused.get("pause_reason")), (11, "spec_change_requires_approval"), paused)
            rid = paused["run_id"]
            self.path.unlink()
            with patch.object(verifiers, "run_cli", side_effect=AssertionError("missing control")):
                code, blocked = self.hub.runner("approve", "--run-id", rid, "--note", "fixture", "--run-now")
            self.assertEqual((code, blocked.get("state")), (1, "BLOCKED"), blocked)
            self.write(self.packet)
            with closing(store.connect(cfg.db_path)) as db:
                row = store.load_run(db, rid)
                self.assertTrue(state_machine._is_retryable_comparison_merge(db, row, context=row["context"]))
                for field, bad in (("sha", "0"*40), ("approved", False), ("fingerprint", "bad")):
                    damaged = deepcopy(row)
                    damaged["context"]["spec_change_approval"][field] = bad
                    self.assertFalse(state_machine._is_retryable_comparison_merge(db, damaged, context=row["context"]))
                for field, bad in (("checked_sha", self.hub.base_sha), ("evidence", []),
                                   ("evidence", [".omb-runner.json: only the policy"])):
                    damaged = deepcopy(row)
                    damaged["context"]["verification_results"]["code-reviewer"][field] = bad
                    self.assertFalse(state_machine._is_retryable_comparison_merge(db, damaged, context=row["context"]))
            code, retry = self.hub.run_deep_review(self.sha, check_reuse=False)
            self.assertEqual((code, retry.get("pause_reason")), (11, "spec_change_requires_approval"), retry)
            self.assertNotEqual(retry["run_id"], rid)
