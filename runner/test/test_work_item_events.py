from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from runner_test_case import IsolatedRunnerTestCase

from omb_runner import cli, state_locks, store
from omb_runner.config import RunnerConfig

RUNNER = Path(__file__).resolve().parents[1] / "bin/omb-runner"
PROC_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
A = 'a' * 40
B = 'b' * 40


class ReaderStudioTest(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / 'state'
        self.db = self.state / 'runner.sqlite3'
        self.item = 'reader-studio'
        repo_lock = self.repo_admission_lock()
        self.assertEqual(repo_lock, RunnerConfig.state_dir / "locks" / "admission.lock")
        self.repo_lock_before = repo_lock.read_bytes() if repo_lock.is_file() else None
        self.cli('register', '--id', self.item, '--project', 'Lagrangian', '--title', 'Reader Studio',
                 '--acceptance', 'Current candidate passes review and GUI', '--candidate-sha', A,
                 '--require-role', 'code', '--require-role', 'gui')
        self.assert_repo_admission_lock_unchanged()

    def test_candidate_and_audit_write_roll_back_together(self):
        from omb_runner import harness_capture, work_items

        with closing(store.connect(self.db)) as conn:
            before = work_items.history(conn, self.item)
            seq = before[-1]["seq"]
            with patch.object(harness_capture, "append", side_effect=OSError("audit unavailable")):
                with self.assertRaisesRegex(OSError, "audit unavailable"):
                    work_items.select_candidate(conn, self.item, B, ["code"], "pm", "retry", 42, seq)
            self.assertFalse(conn.in_transaction)
            self.assertEqual(work_items.history(conn, self.item), before)
            with store.transaction(conn):
                work_items.select_candidate(conn, self.item, B, ["code"], "pm", "retry", 43, seq)
                self.assertTrue(conn.in_transaction)
        with closing(store.connect(self.db)) as conn:
            self.assertEqual(work_items.history(conn, self.item)[-1]["candidate_sha"], B)
            self.assertEqual(len(work_items.history(conn, self.item)), len(before) + 1)

    def cli(self, *args):
        raw = subprocess.check_output([RUNNER, '--state-dir', str(self.state), '--db', str(self.db),
                                       'work-item', *args, '--json'])
        return json.loads(raw)

    def cli_with_boot_id(self, boot_id_path, *args):
        output = io.StringIO()
        with (patch.object(state_locks, "BOOT_ID_PATH", Path(boot_id_path)),
              redirect_stdout(output)):
            code = cli.main(["--state-dir", str(self.state), "--db", str(self.db),
                             "work-item", *args, "--json"])
        return code, json.loads(output.getvalue())

    def register_args(self, item_id, title="Temporary"):
        return ["register", "--id", item_id, "--project", "Lagrangian",
                "--title", title, "--acceptance", "Fixture acceptance",
                "--candidate-sha", A, "--require-role", "code"]

    def db_snapshot(self):
        return {path.name: path.read_bytes()
                for path in self.state.glob(self.db.name + "*") if path.is_file()}

    def repo_admission_lock(self):
        return RUNNER.parents[1] / "state/locks/admission.lock"

    def assert_repo_admission_lock_unchanged(self):
        lock = self.repo_admission_lock()
        if self.repo_lock_before is None:
            self.assertFalse(lock.exists(), f"unexpected repository admission lock: {lock}")
        else:
            self.assertTrue(lock.is_file(), f"repository admission lock removed: {lock}")
            self.assertEqual(lock.read_bytes(), self.repo_lock_before)

    def run_for(self, run, sha):
        with closing(store.connect(self.db)) as conn:
            store.create_run(conn, run_id=run, task_id='task', plan_id='plan', repo_root=str(self.root),
                             base_sha=sha, work_item_id=self.item, context={})
            for state in ('PLAN_VALIDATED', 'MODEL_SELECTED', 'VERIFYING'):
                store.commit_step(conn, run, next_state=state, reason='fixture', context={})

    def result(self, run, role, sha, attempt=1, **extra):
        record = store.AttemptRecord('verify:' + role, attempt, 'ok', 10, 11, exit_code=0)
        vr = dict(checked_sha=sha, verdict='pass', **extra)
        with closing(store.connect(self.db)) as conn:
            store.commit_step(conn, run, next_state='VERIFYING', reason='verified',
                              context={'work_item_role_checkouts': {role: store.load_run(conn, run)['current_sha']},
                                       'verification_results': {role: vr}}, attempt_record=record)

    def test_reader_studio_cycle_and_cursor(self):
        self.run_for('review-a', A)
        self.run_for('gui-a', A)
        with ThreadPoolExecutor(2) as pool:
            checks = [pool.submit(self.result, run, role, A) for run, role in [('review-a','code'), ('gui-a','gui')]]
            for check in checks:
                check.result()
        reached = self.cli('status', '--id', self.item)
        self.assertEqual(reached['state'], 'reached')
        self.assertEqual(len(reached['last_reached']['evidence']), 2)
        self.result('gui-a', 'gui', A)
        cursor = self.cli('list')['cursor']
        reopened = self.cli('reopen', '--id', self.item, '--candidate-sha', B, '--requested-by', 'pm',
                            '--expected-seq', str(reached['as_of_seq']), '--reason', 'replacement candidate')
        self.assertEqual(reopened['state'], 'reopened')
        self.result('review-a', 'code', A, 2)
        self.run_for('review-b', B)
        self.run_for('gui-b', B)
        self.result('gui-b', 'gui', A)
        self.result('review-b', 'code', B)
        partial = self.cli('status', '--id', self.item)
        self.assertEqual([c['status'] for c in partial['checks']], ['pass', 'no_evidence'])
        self.result('gui-b', 'gui', B, 2, unverified_items=['GUI pending'])
        self.assertEqual(self.cli('status', '--id', self.item)['checks'][1]['status'], 'unverified')
        self.result('gui-b', 'gui', B, 3)
        final = self.cli('status', '--id', self.item)
        self.assertEqual(final['state'], 'reached')
        self.assertEqual(final['pr_merge_status'], 'unknown')
        self.assertEqual([e['candidate_sha'] for e in final['events'] if e['type']=='work_item.goal_reached'], [A, B])
        feed = self.cli('events', '--after', str(cursor))
        self.assertEqual(feed['events'][0]['type'], 'work_item.reopened')
        self.assertEqual(feed['events'][-1], final['last_reached'])
        self.assertEqual(self.cli('events', '--after', str(feed['next_cursor']))['events'], [])

    def test_replaced_run_no_longer_supplies_partial_evidence(self):
        self.run_for('old', A)
        self.result('old', 'code', A)
        self.run_for('new', A)
        goal = self.cli('relate', '--id', self.item, '--run-id', 'new', '--kind', 'supersedes',
                        '--related-run-id', 'old')
        self.assertEqual(goal['checks'][0]['status'], 'no_evidence')
        self.result('old', 'code', A, 2)
        self.result('new', 'gui', A)
        self.assertEqual(self.cli('status', '--id', self.item)['state'], 'in_progress')
        self.result('new', 'code', A)
        goal = self.cli('status', '--id', self.item)
        self.assertEqual({e['run_id'] for e in goal['last_reached']['evidence']}, {'new'})

    def supersede(self, old, new='replacement'):
        return self.cli('relate', '--id', self.item, '--run-id', new,
                        '--kind', 'supersedes', '--related-run-id', old)

    def test_replacing_one_review_preserves_other_evidence_and_original_transition(self):
        for name in ('first', 'second', 'replacement'):
            self.run_for(name, A)
        self.result('first', 'code', A)
        original = self.cli('status', '--id', self.item)['checks'][0]
        self.result('second', 'code', A)
        updated = self.supersede('second')
        self.assertEqual(updated['checks'][0], original)
        self.assertEqual(updated['events'][-1]['check'], original)
        self.assertEqual(self.supersede('second')['as_of_seq'], updated['as_of_seq'])
        self.result('replacement', 'gui', A)
        goal = self.cli('status', '--id', self.item)
        self.assertEqual(goal['state'], 'reached')
        self.assertEqual({e['run_id'] for e in goal['last_reached']['evidence']}, {'first', 'replacement'})
        self.assertEqual(sum(e['type'] == 'work_item.goal_reached' for e in goal['events']), 1)

    def test_supersession_keeps_latest_remaining_verdict_even_if_unverified(self):
        for name in ('first', 'uncertain', 'latest', 'replacement'):
            self.run_for(name, A)
        self.result('first', 'code', A)
        self.result('uncertain', 'code', A, unverified_items=['manual step'])
        self.result('latest', 'code', A)
        remaining = self.supersede('latest')
        self.assertEqual(remaining['checks'][0]['status'], 'unverified')
        self.result('replacement', 'gui', A)
        self.assertEqual(self.cli('status', '--id', self.item)['state'], 'in_progress')
        goal = self.supersede('uncertain')
        self.assertEqual(goal['state'], 'reached')
        self.assertEqual({e['run_id'] for e in goal['last_reached']['evidence']}, {'first', 'replacement'})

    def test_supersession_never_revives_a_past_epoch_or_another_superseded_run(self):
        self.run_for('past', A)
        self.result('past', 'code', A)
        previous = self.cli('status', '--id', self.item)
        self.cli('reopen', '--id', self.item, '--candidate-sha', A, '--requested-by', 'pm',
                 '--expected-seq', str(previous['as_of_seq']), '--reason', 'fresh evidence required')
        for name in ('first', 'second', 'replacement'):
            self.run_for(name, A)
        self.result('first', 'code', A)
        self.result('second', 'code', A)
        self.supersede('first')
        self.assertEqual(self.supersede('second')['checks'][0]['status'], 'no_evidence')
        self.result('replacement', 'gui', A)
        self.assertIsNone(self.cli('status', '--id', self.item)['last_reached'])

    def test_temp_admission_lock_gates_writes_but_not_reads(self):
        lock = self.state / "locks" / "admission.lock"
        self.assertTrue(lock.is_file())
        self.assertFalse(lock.is_symlink())
        self.assert_repo_admission_lock_unchanged()

        boot_id_file = self.root / "boot_id"
        boot_id_file.write_bytes(b"fixture-boot-id\n")
        marker = boot_id_file.read_bytes()
        lock.write_bytes(marker)

        code, read = self.cli_with_boot_id(boot_id_file, "status", "--id", self.item)
        self.assertEqual(code, 0)
        self.assertEqual(read["work_item_id"], self.item)
        self.assertEqual(lock.read_bytes(), marker)

        db_before = self.db_snapshot()
        code, rejected = self.cli_with_boot_id(
            boot_id_file, *self.register_args("blocked", "Blocked"))
        self.assertEqual(code, 2)
        self.assertEqual(rejected["error"], "vm_shutdown_pending")
        self.assertEqual(lock.read_bytes(), marker)
        self.assertEqual(self.db_snapshot(), db_before)
        self.assertEqual([item["work_item_id"] for item in self.cli("list")["items"]], [self.item])
        self.assert_repo_admission_lock_unchanged()

        if PROC_BOOT_ID.is_file():
            real_boot_id = PROC_BOOT_ID.read_bytes()
            lock.write_bytes(real_boot_id)
            self.assertEqual(self.cli("status", "--id", self.item)["work_item_id"], self.item)
            self.assertEqual(lock.read_bytes(), real_boot_id)
            db_before = self.db_snapshot()
            rejected = subprocess.run(
                [RUNNER, "--state-dir", str(self.state), "--db", str(self.db),
                 "work-item", *self.register_args("blocked-proc", "Blocked"), "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertEqual(json.loads(rejected.stdout)["error"], "vm_shutdown_pending")
            self.assertEqual(lock.read_bytes(), real_boot_id)
            self.assertEqual(self.db_snapshot(), db_before)
            self.assertEqual([item["work_item_id"] for item in self.cli("list")["items"]], [self.item])
            self.assert_repo_admission_lock_unchanged()
        self.assert_repo_admission_lock_unchanged()

    def test_temp_admission_lock_allows_unavailable_or_nonmatching_boot(self):
        lock = self.state / "locks" / "admission.lock"
        self.assertTrue(lock.is_file())
        self.assertFalse(lock.is_symlink())
        self.assert_repo_admission_lock_unchanged()

        boot_id_file = self.root / "boot_id"
        boot_id_file.write_bytes(b"current-boot\n")
        marker = b"previous-boot\n"
        lock.write_bytes(marker)
        code, read = self.cli_with_boot_id(boot_id_file, "status", "--id", self.item)
        self.assertEqual(code, 0)
        self.assertEqual(read["work_item_id"], self.item)
        self.assertEqual(lock.read_bytes(), marker)
        code, created = self.cli_with_boot_id(
            boot_id_file, *self.register_args("allowed-nonmatching"))
        self.assertEqual(code, 0)
        self.assertEqual(created["work_item_id"], "allowed-nonmatching")
        self.assertEqual(lock.read_bytes(), marker)

        missing_boot_id = self.root / "missing-boot-id"
        marker = b"stale-boot\n"
        lock.write_bytes(marker)
        code, read = self.cli_with_boot_id(missing_boot_id, "status", "--id", self.item)
        self.assertEqual(code, 0)
        self.assertEqual(read["work_item_id"], self.item)
        self.assertEqual(lock.read_bytes(), marker)
        code, created = self.cli_with_boot_id(
            missing_boot_id, *self.register_args("allowed-unavailable"))
        self.assertEqual(code, 0)
        self.assertEqual(created["work_item_id"], "allowed-unavailable")
        self.assertEqual(lock.read_bytes(), marker)

        self.assertEqual(
            {item["work_item_id"] for item in self.cli("list")["items"]},
            {self.item, "allowed-nonmatching", "allowed-unavailable"})
        self.assert_repo_admission_lock_unchanged()

    def test_attach_old_writer_replays_exact_candidate_once(self):
        with closing(store.connect(self.db)) as conn:
            store.create_run(conn, run_id='legacy', task_id='task', plan_id='old-plan', repo_root=str(self.root),
                             base_sha=A, context={})
            for state in ('PLAN_VALIDATED', 'MODEL_SELECTED', 'VERIFYING'):
                store.commit_step(conn, 'legacy', next_state=state, reason='fixture', context={})
            vr = dict(checked_sha=A, verdict='pass', unverified_items=[])
            ctx = {'verification_preflight': {'candidate_sha': A, 'dirty': False},
                   'verification_results': {'gui': vr}}
            rec = store.AttemptRecord('verify:gui', 1, 'ok', 10, 11, exit_code=0)
            store.commit_step(conn, 'legacy', next_state='GATING', reason='verified', context=ctx, attempt_record=rec)
        first = self.cli('attach', '--id', self.item, '--run-id', 'legacy')
        second = self.cli('attach', '--id', self.item, '--run-id', 'legacy')
        self.assertEqual(first['as_of_seq'], second['as_of_seq'])
        self.assertEqual(first['checks'][1]['evidence'][0]['run_id'], 'legacy')

    def test_attach_points_to_original_verification_not_later_gate(self):
        with closing(store.connect(self.db)) as conn:
            store.create_run(conn, run_id="finished", task_id="task", plan_id="old", repo_root=str(self.root),
                             base_sha=A, context={}, now=1)
            for i, state in enumerate(("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"), 2):
                store.commit_step(conn, "finished", next_state=state, reason="fixture", context={}, now=i)
            verified = dict(checked_sha=A, verdict="pass", unverified_items=[])
            ctx = dict(verification_preflight=dict(candidate_sha=A, dirty=False),
                       verification_results={"gui": verified, "code": verified})
            records = [store.AttemptRecord("verify:" + role, 1, "ok", 4, 5, exit_code=0)
                       for role in ("gui", "code")]
            store.commit_step(conn, "finished", next_state="GATING", reason="verified",
                              context=ctx, attempt_records=records, now=5)
            seq = store.list_transition_events(conn, "finished")[-1]["seq"]
            store.commit_step(conn, "finished", next_state="DONE", reason="complete", context=ctx, now=6,
                              attempt_record=store.AttemptRecord("gate", 1, "ok", 5, 6, exit_code=0))
        first = self.cli("attach", "--id", self.item, "--run-id", "finished")
        items = [c["evidence"][0] for c in first["checks"] if c["evidence"]]
        self.assertEqual({e["step_name"] for e in items}, {"verify:gui", "verify:code"})
        self.assertEqual({(e["checked_at"], e["transition_seq"]) for e in items}, {(5, seq)})

    def test_card_progress_requires_an_actual_return_or_repeated_attempt(self):
        self.run_for('r', A)
        with closing(store.connect(self.db)) as conn:
            def move(state, step, number, status):
                record = store.AttemptRecord(step, number, status, 10, 11)
                store.commit_step(conn, 'r', next_state=state, reason='fixture', context={}, attempt_record=record)

            def progress():
                return self.cli('status', '--id', self.item)['progress'][0]

            move('VERIFYING', 'verify:gui', 1, 'fail')
            self.assertFalse(progress()['returned'])
            self.assertEqual(progress()['current'], 'verify')
            move('VERIFYING', 'verify:gui', 2, 'ok')
            self.assertEqual(progress()['retry'], {'step_name': 'verify:gui', 'attempt': 2})
            move('GATING', 'verify:code', 1, 'fail')
            move('FIX_LOOP', 'gate', 1, 'fail')
            self.assertTrue(progress()['returned'])
            self.assertEqual(progress()['current'], 'implement')
            move('EXECUTING', 'fix', 1, 'ok')
            self.assertIsNone(progress()['retry'])

    def test_only_clean_unchanged_checkout_can_complete_goal(self):
        from unittest.mock import patch
        from omb_runner import state_machine
        from omb_runner.config import RunnerConfig

        def verify(conn, config, run, ctx, spec, **kwargs):
            ctx["verification_results"] = {"gui": {"checked_sha": A, "verdict": "pass"}}
            return [store.AttemptRecord("verify:gui", 1, "ok", 10, 11, exit_code=0)], "ok", None

        self.run_for("review", A)
        self.result("review", "code", A)
        import hashlib
        empty = hashlib.sha256(b"").hexdigest()
        clean = (0, {"result": {"head": A, "dirty": False}}, "")
        for name, after in [
            ("dirty", (0, {"result": {"head": A, "dirty": True}}, "")),
            ("moved", (0, {"result": {"head": B, "dirty": False}}, "")),
            ("unknown", (1, None, "status failed")),
            ("hidden", clean),
            ("clean", clean),
        ]:
            self.run_for(name, A)
            with self.subTest(name=name), closing(store.connect(self.db)) as conn:
                run = store.load_run(conn, name)
                run["context"].update(task_snapshot={}, work_item_verified_checkout=A,
                                      verification_preflight={"candidate_sha": A, "dirty": False,
                                                              "snapshot_version": state_machine.integrations.POLICY_SNAPSHOT_VERSION,
                                                              "results": [], "failures": [], "warnings": [],
                                                              "invariant_rules": [], "invariant_results": [],
                                                              "fingerprint": empty},
                                      verification_policy={}, verification_plan={"test_commands": []},
                                      verification_specs=[dict(role="gui", strategy="gui-background",
                                                               read_only=False, resources=[])])
                with (patch.object(state_machine, "_policy_snapshot", side_effect=[empty, empty, "hidden" if name == "hidden" else empty]),
                      patch.object(state_machine.integrations, "repo_status", side_effect=[clean, after]),
                      patch.object(state_machine.verifiers, "run_specialized_verifier", side_effect=verify) as verifier):
                    state_machine._handle_verifying(conn, RunnerConfig(), run, lambda: 12)
                verifier.assert_called_once()
                goal = self.cli("status", "--id", self.item)
                self.assertEqual(goal["state"], "reached" if name == "clean" else "in_progress")
                replay = self.cli("attach", "--id", self.item, "--run-id", name)
                self.assertEqual(replay["state"], goal["state"])

    def test_later_clean_role_cannot_certify_an_earlier_dirty_result(self):
        from omb_runner.work_items import eligible_results
        ctx = {"verification_preflight": {"candidate_sha": A, "dirty": False},
               "verification_results": {"gui": {"checked_sha": A}, "code": {"checked_sha": A}},
               "work_item_role_checkouts": {"gui": None, "code": A}}
        for replay in (True, False):
            self.assertEqual(list(eligible_results(ctx, A, replay=replay)), ["code"])
        del ctx["work_item_role_checkouts"]
        ctx["work_item_verified_checkout"] = None
        ctx["gate_summary"] = {"checks": {"repo_status": {"head": A, "dirty": False}}}
        self.assertFalse(eligible_results(ctx, A, replay=True))
