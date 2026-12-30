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
