import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('acceptance_common', ROOT / 'common_tools.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.plan = {
            'schema_version': 1, 'project_id': 'fixture', 'plan_id': 'fixture-plan', 'task_id': 'fixture-task',
            'revision': 'a' * 40, 'artifact_id': 'sha256:' + 'b' * 64,
            'target_surface': 'native',
            'features': [{'id': 'toc', 'required_modes': ['native_interaction']},
                         {'id': 'settings', 'required_modes': ['native_interaction']}],
            'cases': [{'id': x, 'task_ref': 'logical-test:' + x, 'feature_id': x, 'owner': 'Tester', 'role': 'native tester',
                       'mode': 'native_interaction', 'steps': ['Activate the named control'],
                       'expected': ['Observe the requested result'], 'preconditions': ['Owned isolated fixture'], 'required': True}
                      for x in ('toc', 'settings')]}
        self.results = {k: copy.deepcopy(self.plan[k]) for k in
                        ('schema_version', 'project_id', 'plan_id', 'task_id', 'revision', 'artifact_id')}
        self.results['cases'] = [
            {'id': x, 'owner': 'Tester', 'status': 'passed', 'mode': 'native_interaction',
             'revision': 'a' * 40, 'artifact_id': self.plan['artifact_id'],
             'assignment_ref': 'fixture-only-assignment', 'result_ref': 'fixture-only-report', 'observed': 'Fixture expected result',
             'observed_at': '2026-11-18T01:00:00+09:00',
             'evidence': ['fixture-only://not-executed/' + x]}
            for x in ('toc', 'settings')]
        for case, row in zip(self.plan['cases'], self.results['cases']):
            row['contract_sha256'] = m.acceptance_contract_sha256(self.plan, case)

    def check(self, with_results=True):
        from types import SimpleNamespace
        p, r = self.root / 'plan.json', self.root / 'results.json'
        p.write_text(json.dumps(self.plan))
        r.write_text(json.dumps(self.results))
        return m.acceptance_check(SimpleNamespace(plan=str(p), results=str(r) if with_results else None))

    def codes(self, with_results=True):
        result, ok = self.check(with_results)
        self.assertFalse(ok)
        return {i['code'] for i in result['issues']}

    def test_complete_declarations_are_not_execution_verification(self):
        result, ok = self.check()
        self.assertTrue(ok)
        self.assertEqual(result['reported_passed_cases'], 2)
        self.assertFalse(result['evidence_verified'])
        self.assertFalse(result['product_verified'])
        self.assertFalse(result['execution_authorized'])

    def test_plan_only_does_not_claim_reports_exist(self):
        result, ok = self.check(False)
        self.assertTrue(ok)
        self.assertEqual(result['phase'], 'bound')
        self.assertEqual(result['reported_passed_cases'], 0)

    def test_omitted_feature_is_detected_from_plan_scope(self):
        self.plan['cases'].pop()
        self.assertIn('missing_feature_coverage', self.codes(False))

    def test_optional_case_cannot_cover_a_required_mode(self):
        self.plan['cases'][0]['required'] = False
        self.assertIn('missing_feature_coverage', self.codes(False))

    def test_missing_assignment_and_behavior_fields(self):
        for field, code in [('owner', 'missing_owner'), ('steps', 'missing_steps'), ('expected', 'missing_expected')]:
            with self.subTest(field=field):
                old = self.plan['cases'][0].pop(field)
                self.assertIn(code, self.codes(False))
                self.plan['cases'][0][field] = old

    def test_capture_cannot_replace_interaction(self):
        self.results['cases'][0]['mode'] = 'native_visual'
        self.assertIn('case_identity_mismatch', self.codes())

    def test_browser_cannot_replace_native(self):
        self.plan['cases'][0]['mode'] = 'headless_interaction'
        self.assertIn('surface_evidence_mismatch', self.codes(False))
        self.assertIn('missing_feature_coverage', self.codes(False))

    def test_stale_outer_and_per_case_identity(self):
        for level in ('outer', 'case'):
            for field, bad in [('revision', 'c' * 40), ('artifact_id', 'sha256:' + 'd' * 64)]:
                with self.subTest(level=level, field=field):
                    obj = self.results if level == 'outer' else self.results['cases'][0]
                    old = obj[field]; obj[field] = bad
                    self.assertIn('identity_mismatch' if level == 'outer' else 'case_identity_mismatch', self.codes())
                    obj[field] = old

    def test_missing_or_wrong_report_owner(self):
        self.results['cases'][0]['owner'] = 'Other reviewer'
        self.assertIn('case_identity_mismatch', self.codes())

    def test_missing_cases_and_extra_cases(self):
        self.results['cases'].pop()
        self.assertIn('missing_result', self.codes())
        extra = copy.deepcopy(self.results['cases'][0]); extra['id'] = 'extra'
        self.results['cases'].append(extra)
        self.assertIn('unexpected_case', self.codes())

    def test_failed_blocked_and_unverified_do_not_pass(self):
        for status in ('failed', 'blocked', 'unverified', 'not_run'):
            with self.subTest(status=status):
                row = self.results['cases'][0]
                row['status'] = status
                row['blocker'] = {'reason': 'Fixture stopped', 'owner': 'Tester', 'next_action': 'Inspect owned fixture'}
                self.assertIn('required_case_not_passed', self.codes())

    def test_blocked_path_must_have_followup(self):
        self.results['cases'][0]['status'] = 'blocked'
        self.assertIn('missing_blocker_followup', self.codes())

    def test_missing_evidence_handoff_and_observation(self):
        for field, code in [('evidence', 'missing_evidence'), ('assignment_ref', 'missing_assignment_ref'), ('result_ref', 'missing_result_ref'),
                            ('observed', 'missing_observed_result'), ('observed_at', 'missing_zoned_observation_time')]:
            with self.subTest(field=field):
                row = self.results['cases'][0]
                old = row.pop(field)
                self.assertIn(code, self.codes())
                row[field] = old

    def test_timezone_is_required(self):
        self.results['cases'][0]['observed_at'] = '2026-11-18T01:00:00'
        self.assertIn('missing_zoned_observation_time', self.codes())

    def test_short_revision_and_zero_scope_are_not_ready(self):
        self.plan['revision'] = 'abc123'
        self.assertIn('expected_full_commit_revision', self.codes(False))
        self.plan['features'] = []; self.plan['cases'] = []
        self.assertIn('empty_acceptance_scope', self.codes(False))

    def test_mutable_artifact_path_is_not_identity(self):
        self.plan['artifact_id'] = '/tmp/Current.app'
        self.assertIn('expected_immutable_artifact_id', self.codes(False))

    def test_null_report_is_not_plan_only_success(self):
        self.results = None
        with self.assertRaises(m.ToolError):
            self.check()

    def test_duplicate_ids_and_non_boolean_required_are_rejected(self):
        self.plan['cases'].append(copy.deepcopy(self.plan['cases'][0]))
        with self.assertRaises(m.ToolError): self.check(False)
        self.plan['cases'].pop(); self.plan['cases'][0]['required'] = 1
        with self.assertRaises(m.ToolError): self.check(False)

    def test_malformed_mode_feature_and_status_do_not_crash(self):
        self.plan['cases'][0]['mode'] = []
        self.plan['cases'][0]['feature_id'] = {}
        self.results['cases'][0]['status'] = []
        self.assertIn('invalid_evidence_mode', self.codes())
        self.assertIn('unknown_feature', self.codes())
        self.assertIn('invalid_case_status', self.codes())

    def test_multiple_required_modes_need_separate_cases(self):
        self.plan['features'][0]['required_modes'].append('code_review')
        self.assertIn('missing_feature_coverage', self.codes(False))

    def test_cli_never_executes_evidence_references(self):
        marker = self.root / 'should-not-exist'
        self.results['cases'][0]['evidence'] = ['$(touch ' + str(marker) + ')']
        self.check()
        proc = subprocess.run([str(ROOT / 'bin/omb-common'), 'acceptance-check',
                               '--plan', str(self.root / 'plan.json'), '--results', str(self.root / 'results.json')],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(marker.exists())
        self.assertFalse(json.loads(proc.stdout)['result']['product_verified'])

    def test_versions_align(self):
        self.assertEqual((ROOT / 'VERSION').read_text().strip(), m.VERSION)
        self.assertEqual(json.loads((ROOT / 'catalog.json').read_text())['version'], m.VERSION)

    def test_optional_results_still_need_valid_identity_and_state(self):
        optional = copy.deepcopy(self.plan['cases'][0])
        optional.update(id='optional', required=False)
        self.plan['cases'].append(optional)
        result = copy.deepcopy(self.results['cases'][0]); result['id'] = 'optional'
        result['contract_sha256'] = m.acceptance_contract_sha256(self.plan, optional)
        self.results['cases'].append(result)
        for field, bad, expected in [('owner', 'Other', 'case_identity_mismatch'),
                                      ('revision', 'd' * 40, 'case_identity_mismatch'),
                                      ('status', [], 'invalid_case_status'),
                                      ('status', 'blocked', 'missing_blocker_followup')]:
            with self.subTest(field=field, bad=bad):
                old = result[field]; result[field] = bad
                self.assertIn(expected, self.codes())
                result[field] = old
        result['status'] = 'blocked'
        result['blocker'] = {'reason': 'Optional fixture', 'owner': 'Tester', 'next_action': 'Document limitation'}
        value, ok = self.check()
        self.assertTrue(ok)
        self.assertEqual(value['reported_status_counts']['blocked'], 1)

    def test_gui_git_identity_is_not_an_app_hash(self):
        self.plan['artifact_id'] = 'git:' + 'a' * 40
        self.assertIn('gui_artifact_requires_sha256', self.codes(False))
        self.plan['target_surface'] = 'files'
        self.plan['features'][0]['required_modes'] = ['code_review']
        self.plan['features'][1]['required_modes'] = ['code_review']
        for case in self.plan['cases']: case['mode'] = 'code_review'
        self.assertTrue(self.check(False)[1])

    def test_numeric_overflow_is_a_structured_error(self):
        for key in ('project_id', 'task_id', 'revision', 'artifact_id'):
            for value in ('1e400', '-1e400'):
                with self.subTest(key=key, value=value):
                    path = self.root / 'overflow.json'
                    path.write_text('{"' + key + '":' + value + '}')
                    proc = subprocess.run([str(ROOT / 'bin/omb-common'), 'acceptance-check', '--plan', str(path)], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 2)
                    self.assertEqual(json.loads(proc.stdout)['error'], 'nonfinite_json_number')
                    self.assertNotIn('Traceback', proc.stderr)

    def test_design_phase_does_not_need_an_unbuilt_artifact_or_owner(self):
        self.plan['stage'] = 'design'
        self.plan.pop('revision'); self.plan.pop('artifact_id')
        for case in self.plan['cases']: case.pop('owner')
        value, ok = self.check(False)
        self.assertTrue(ok)
        self.assertEqual(value['phase'], 'design')
        with self.assertRaises(m.ToolError): self.check()

    def test_design_needs_role_preconditions_and_task_mapping(self):
        self.plan['stage'] = 'design'
        for field, expected in [('role', 'missing_required_role'), ('preconditions', 'missing_preconditions'), ('task_ref', 'missing_task_ref')]:
            with self.subTest(field=field):
                old = self.plan['cases'][0].pop(field)
                self.assertIn(expected, self.codes(False))
                self.plan['cases'][0][field] = old

    def test_queue_receipt_alone_is_not_a_result(self):
        self.results['cases'][0].pop('result_ref')
        self.assertIn('missing_result_ref', self.codes())

    def test_changed_case_contract_invalidates_old_pass(self):
        for field, value in [('steps', ['Different action']), ('expected', ['Different outcome']),
                              ('preconditions', ['Different fixture']), ('task_ref', 'new-logical-task')]:
            with self.subTest(field=field):
                old = self.plan['cases'][0][field]
                self.plan['cases'][0][field] = value
                self.assertIn('case_contract_mismatch', self.codes())
                self.plan['cases'][0][field] = old


if __name__ == '__main__':
    unittest.main()
