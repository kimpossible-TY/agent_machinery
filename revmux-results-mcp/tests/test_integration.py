"""Pinned offline producer -> frozen MCP fixture -> actual stdio.

Only disposable copies execute. The durable producer is read-only, and the MCP
server never imports this test or learns the producer's location.
"""
import ast
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_server import server
from test_stdio import Client

ROOT = Path(__file__).resolve().parents[1]
PRODUCER = Path(
    os.environ.get(
        'REVMUX_MANUAL_RUNNER_DIR',
        str(ROOT.parent / 'revmux-manual-runner'),
    )
)
FROZEN_PINS = {
    'runner.py': '13f180ce2d1226f021fdc119ae34db1e15c0a71080ec3245d06c3f2cae84b2aa',
    'contract.schema.json': '8edbc3a3aa893eb47999f09e1e2f2115392d32b1fa80657dce83e55656fcf522',
    'fixtures/source.txt': '24cd4bd39ffbd81cfce72aa3c5de1e1d4efd74355176c7a4603ab3a7fd387b7c',
    'fixtures/patch.diff': 'b40edfb514972c716d700a4b5b53c680be3ea35e4166cb751ccd588129e92c1c',
}
# The original snapshot is immutable. Only the live producer's publication
# logic changed. Its schema, patch, source and output bytes must still match.
PINS = {**FROZEN_PINS, 'runner.py': '62b132ab71e56892015e65d19b994a509c2833f6e992602107a6137cb4f8b851'}
OLD_IDENTITY = {
    'review_id': 'mock-review-01', 'task_id': 'mock-synthetic-only', 'run_id': 'mock-01',
    'revision': '6ebc754ec82737e1fd8bef73857791f167901fa4e752c2493feb3da446021011',
}


def fingerprint(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
            for p in root.rglob('*')}


class OfflineIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not PRODUCER.is_dir():
            raise AssertionError(f'Producer directory not found: {PRODUCER}')
        # Missing or changed producer inputs fail this integration check explicitly.
        cls.original_tree = fingerprint(PRODUCER)
        cls.inputs = {name: (PRODUCER / name).read_bytes() for name in PINS}
        for name, digest in PINS.items():
            if hashlib.sha256(cls.inputs[name]).hexdigest() != digest:
                raise AssertionError('Producer changed; review before executing any copy: ' + name)
        # Derive the expected identity from reviewed input constants and schema,
        # never from a returned result or the consumer's own allowlist.
        constants = {}
        for node in ast.parse(cls.inputs['runner.py']).body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                try:
                    constants[node.targets[0].id] = ast.literal_eval(node.value)
                except (ValueError, TypeError):
                    pass
        cls.expected = {field: constants[name] for field, name in (
            ('review_id', 'REVIEW_ID'), ('task_id', 'TASK_ID'), ('run_id', 'RUN_ID'), ('revision', 'REVISION'))}
        schema = json.loads(cls.inputs['contract.schema.json'])
        for field, value in cls.expected.items():
            assert schema['properties'][field]['const'] == value
        assert hashlib.sha256(cls.inputs['fixtures/patch.diff']).hexdigest() == cls.expected['revision']
        assert hashlib.sha256(cls.inputs['fixtures/source.txt']).hexdigest() == constants['SOURCE_SHA256']
        assert schema['properties']['finder_expected']['const'] == constants['FINDER_EXPECTED'] == 2

    def tearDown(self):
        self.assertEqual(fingerprint(PRODUCER), self.original_tree, 'Durable producer must remain unchanged')

    @contextmanager
    def producer_copy(self):
        with tempfile.TemporaryDirectory(prefix='.integration-', dir=ROOT) as directory:
            root = Path(directory)
            (root / 'fixtures').mkdir()
            for name, raw in self.inputs.items():
                (root / name).write_bytes(raw)
            yield root

    def cli(self, root, operation):
        return subprocess.run([sys.executable, '-I', '-B', str(root / 'runner.py'),
                               operation, self.expected['review_id']],
                              capture_output=True, timeout=5, cwd=root)

    @contextmanager
    def loaded_copy(self, root):
        spec = importlib.util.spec_from_file_location('offline_runner_copy', root / 'runner.py')
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
            yield module
        finally:
            del sys.modules[spec.name]

    def assert_rejected_by_stdio(self, raw):
        # Deliberately keep the approved digest while supplying unapproved bytes
        # in an isolated MCP copy. Never edit the installed fixture during tests.
        with tempfile.TemporaryDirectory(prefix='.mcp-negative-', dir=ROOT) as directory:
            root = Path(directory)
            (root / 'server.py').write_bytes((ROOT / 'server.py').read_bytes())
            (root / 'fixtures').mkdir()
            (root / 'fixtures/mock-result.json').write_bytes(raw)
            with Client(root / 'server.py') as client:
                client.initialize()
                response = client.lookup('get_mock_review_result', {
                    key: self.expected[key] for key in ('task_id', 'run_id')})['result']
                self.assertTrue(response['isError'])
                self.assertNotIn('structuredContent', response)

    def test_legacy_mismatch_rejected_before_any_alignment(self):
        current = json.loads(server.MOCK_FIXTURE.read_bytes())
        legacy = dict(current, **OLD_IDENTITY)
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            server.validate_mock_result(legacy, expected=self.expected)
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            server.validate_mock_result(current, expected=OLD_IDENTITY)
        provenance = json.loads((ROOT / 'MOCK_PROVENANCE.json').read_bytes())
        self.assertEqual(provenance['producer_files_sha256'], FROZEN_PINS)
        self.assertEqual(server.GENERATED_RUNNER_SHA256, PINS['runner.py'])
        self.assertEqual(provenance['expected_identity_from_pinned_inputs'], self.expected)
        self.assertEqual(server.MOCK_IDENTITY, self.expected)
        self.assertEqual((ROOT / 'fixtures/mock-synthetic.patch').read_bytes(), self.inputs['fixtures/patch.diff'])

    def test_generated_cli_bytes_are_frozen_and_returned_identically_typed(self):
        outputs = []
        for _ in range(2):
            with self.producer_copy() as root:
                status = self.cli(root, 'status')
                self.assertEqual(status.returncode, 4)
                self.assertEqual(json.loads(status.stdout)['record_state'], 'not_started')
                self.assertFalse((root / 'state').exists())
                process = self.cli(root, 'run')
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertEqual(process.stderr, b'')
                raw = (root / 'state' / self.expected['review_id'] / 'result.json').read_bytes()
                self.assertEqual(raw, process.stdout)
                self.assertEqual(self.cli(root, 'result').stdout, raw)
                duplicate = self.cli(root, 'run')
                self.assertEqual(duplicate.returncode, 3)
                self.assertEqual(json.loads(duplicate.stderr), {'error': 'duplicate_request'})
                outputs.append(raw)
        self.assertEqual(outputs[0], outputs[1])
        raw = outputs[0]
        self.assertEqual(raw, server.MOCK_FIXTURE.read_bytes())
        self.assertEqual(hashlib.sha256(raw).hexdigest(), server.MOCK_FIXTURE_SHA256)
        expected_record = server.decode_mock_result(raw, expected=self.expected)
        with Client() as client:
            client.initialize()
            args = {key: self.expected[key] for key in ('task_id', 'run_id')}
            result = client.lookup('get_mock_review_result', args)['result']
            self.assertFalse(result['isError'])
            self.assertEqual(result['structuredContent']['record_kind'], 'manual_runner_mock_fixture')
            returned = result['structuredContent']['result']
            self.assertEqual(returned, expected_record)
            self.assertEqual({key: type(value) for key, value in returned.items()},
                             {key: type(value) for key, value in expected_record.items()})
            self.assertEqual(server.encoded(returned).encode() + b'\n', raw)
            self.assertIn('"result":' + raw.decode().rstrip('\n'), result['content'][0]['text'])
            self.assertEqual(json.loads(result['content'][0]['text']), result['structuredContent'])

    def test_actual_and_mock_ids_cannot_cross_channels(self):
        actual = {'task_id': 'human-synthetic-only', 'run_id': '01'}
        mock = {key: self.expected[key] for key in ('task_id', 'run_id')}
        with Client() as client:
            client.initialize()
            for tool, args in (('get_review_status', mock), ('get_review_result', mock),
                               ('get_mock_review_result', actual),
                               ('get_mock_review_result', {key: OLD_IDENTITY[key] for key in mock})):
                with self.subTest(tool=tool, args=args):
                    self.assertTrue(client.lookup(tool, args)['result']['isError'])
            self.assertEqual(client.lookup('get_review_result', actual)['result']['structuredContent'],
                             json.loads((ROOT / 'fixtures/approved-result.json').read_bytes()))
        self.assertEqual(hashlib.sha256((ROOT / 'fixtures/approved-result.json').read_bytes()).hexdigest(),
                         'feddbee8a9285b6b8458d8386e96c26e35a89818c7f94b9d973025671b14b80d')
        self.assertEqual(hashlib.sha256((ROOT / 'PROVENANCE.json').read_bytes()).hexdigest(),
                         '1331273db0c11e1e1e9db2b699e34318210ed4857cccba3c3d76ab9326c5ca1d')

    def test_generated_failure_timeout_and_missing_finder_are_not_success(self):
        for scenario, state, code in (('failure', 'failed', 1), ('timeout', 'timed_out', 124),
                                       ('incomplete', 'failed', 1)):
            with self.subTest(scenario=scenario), self.producer_copy() as root, self.loaded_copy(root) as runner:
                # Internal test seam only; no new runner or MCP CLI option.
                evidence = runner._mock_execute(scenario)
                with patch.object(runner, '_mock_execute', return_value=evidence):
                    produced = runner.run(self.expected['review_id'])
                process = self.cli(root, 'result')
                self.assertEqual(process.returncode, code)
                record = server.decode_mock_result(process.stdout, expected=self.expected)
                self.assertEqual(record, produced)
                self.assertEqual((record['state'], record['verification_verdict'], record['finder_reported']),
                                 (state, None, 1))
                with self.assertRaises(ValueError):
                    server.validate_mock_result(dict(record, state='succeeded', verification_verdict='confirmed'),
                                                expected=self.expected)
                self.assert_rejected_by_stdio(process.stdout)

    def test_interrupted_or_incomplete_record_never_becomes_success(self):
        with self.producer_copy() as root, self.loaded_copy(root) as runner:
            with patch.object(runner, '_mock_execute', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                runner.run(self.expected['review_id'])
            status = self.cli(root, 'status')
            self.assertEqual(status.returncode, 4)
            self.assertEqual(json.loads(status.stdout)['record_state'], 'incomplete')
            unavailable = self.cli(root, 'result')
            self.assertEqual(unavailable.returncode, 2)
            self.assertEqual(unavailable.stdout, b'')
            self.assertEqual(json.loads(unavailable.stderr), {'error': 'result_unavailable'})
            self.assertFalse((root / 'state' / self.expected['review_id'] / 'result.json').exists())
            for raw in (status.stdout, unavailable.stdout):
                with self.assertRaises(ValueError):
                    server.decode_mock_result(raw, expected=self.expected)
                self.assert_rejected_by_stdio(raw)
        incomplete = json.loads(server.MOCK_FIXTURE.read_bytes())
        del incomplete['verification_verdict']
        raw = json.dumps(incomplete).encode()
        with self.assertRaises(ValueError):
            server.decode_mock_result(raw, expected=self.expected)
        self.assert_rejected_by_stdio(raw)


if __name__ == '__main__':
    unittest.main()
