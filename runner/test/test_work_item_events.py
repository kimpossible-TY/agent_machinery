from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase

from omb_runner import store

RUNNER = Path(__file__).resolve().parents[1] / "bin/omb-runner"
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
        self.cli('register', '--id', self.item, '--project', 'Lagrangian', '--title', 'Reader Studio',
                 '--acceptance', 'Current candidate passes review and GUI', '--candidate-sha', A,
                 '--require-role', 'code', '--require-role', 'gui')

    def cli(self, *args):
        raw = subprocess.check_output([RUNNER, '--state-dir', str(self.state), '--db', str(self.db),
                                       'work-item', *args, '--json'])
        return json.loads(raw)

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

    def test_temp_admission_lock_gates_writes_but_not_reads(self):
        lock = self.state / "locks" / "admission.lock"
        self.assertTrue(lock.is_file())
        self.assertFalse(lock.is_symlink())
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_bytes()
        lock.write_bytes(boot_id)
        self.assertEqual(self.cli("status", "--id", self.item)["work_item_id"], self.item)
        self.assertEqual(lock.read_bytes(), boot_id)
        rejected = subprocess.run(
            [RUNNER, "--state-dir", str(self.state), "--db", str(self.db),
             "work-item", "register", "--id", "blocked", "--project", "Lagrangian",
             "--title", "Blocked", "--acceptance", "Rejected", "--candidate-sha", A,
             "--require-role", "code", "--json"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        self.assertEqual(json.loads(rejected.stdout)["error"], "vm_shutdown_pending")
        self.assertEqual(lock.read_bytes(), boot_id)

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
        clean = (0, {"result": {"head": A, "dirty": False}}, "")
        for name, after in [
            ("dirty", (0, {"result": {"head": A, "dirty": True}}, "")),
            ("moved", (0, {"result": {"head": B, "dirty": False}}, "")),
            ("unknown", (1, None, "status failed")),
            ("clean", clean),
        ]:
            self.run_for(name, A)
            with self.subTest(name=name), closing(store.connect(self.db)) as conn:
                run = store.load_run(conn, name)
                run["context"].update(task_snapshot={}, work_item_verified_checkout=A,
                                      verification_preflight={"candidate_sha": A, "dirty": False,
                                                              "fingerprint": "fixture"},
                                      verification_policy={},
                                      verification_specs=[dict(role="gui", strategy="gui-background",
                                                               read_only=False, resources=[])])
                with (patch.object(state_machine, "_policy_snapshot", return_value="fixture"),
                      patch.object(state_machine.integrations, "repo_status", side_effect=[clean, after]),
                      patch.object(state_machine.verifiers, "run_specialized_verifier", verify)):
                    state_machine._handle_verifying(conn, RunnerConfig(), run, lambda: 12)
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
