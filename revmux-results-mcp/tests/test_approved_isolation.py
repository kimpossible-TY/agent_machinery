"""Prove the staged compatibility patch preserves approved-only behavior.

All process/file replacement experiments run against disposable server copies;
the registered application and its process are never read, reconfigured or run.
"""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_server import server, INIT, READY, request, frames
from test_stdio import Client, ACTUAL_ARGS, MOCK_ARGS

ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path(
    os.environ.get(
        'REVMUX_BASELINE_SERVER',
        str(Path.home() / 'Developer' / 'revmux-staged-coupling-20261115' / 'baseline-server.py'),
    )
)
BASELINE_SHA256 = '8f528dba6ce7ca510853df314b522c34bf64cb7f71a04ffd8e94ab40ebe28a69'


class ApprovedIsolationTests(unittest.TestCase):
    def setUp(self):
        if not BASELINE.is_file():
            if 'REVMUX_BASELINE_SERVER' in os.environ:
                self.fail(f'Baseline server not found: {BASELINE}')
            self.skipTest(f'External baseline server not found: {BASELINE}')
        self.before = BASELINE.read_bytes()
        self.assertEqual(hashlib.sha256(self.before).hexdigest(), BASELINE_SHA256)
        self.after = (ROOT / 'server.py').read_bytes()
        self.temp = tempfile.TemporaryDirectory(prefix='.approved-isolation-', dir=ROOT)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'fixtures').mkdir()
        for name in ('approved-result.json', 'mock-result.json'):
            shutil.copyfile(ROOT / 'fixtures' / name, self.root / 'fixtures' / name)
        self.script = self.root / 'server.py'
        self.script.write_bytes(self.before)

    def test_approved_mode_never_constructs_or_reads_any_staged_reader(self):
        with patch.object(server, 'staged_reader', side_effect=AssertionError('No staged constructor')), \
                patch.object(server.StagedReader, 'read', side_effect=AssertionError('No legacy staged read')), \
                patch.object(server.AdapterStagedReader, 'read', side_effect=AssertionError('No adapter read')):
            instance = server.Server(approved_only=True)
            instance.handle(INIT)
            instance.handle(READY)
            names = [t['name'] for t in instance.handle(request('tools/list'))['result']['tools']]
            self.assertEqual(names, ['get_review_status', 'get_review_result'])
            for name in names:
                response = instance.handle(request('tools/call', {'name': name, 'arguments': ACTUAL_ARGS}))
                self.assertFalse(response['result']['isError'])
            for name in ('get_staged_review_result', 'get_generated_mock_result', 'get_mock_review_result'):
                response = instance.handle(request('tools/call', {'name': name, 'arguments': ACTUAL_ARGS,
                                                                  '_meta': {'staged_root': str(self.root)}}))
                self.assertEqual(response['error']['code'], -32602)

    def test_approved_wire_corpus_is_byte_identical_before_and_after_patch(self):
        messages = [INIT, READY, request('ping'), request('tools/list'),
                    request('tools/list', {'_meta': {'mode': 'staged_test', 'approved_only': False}})]
        for name in ('get_review_status', 'get_review_result', 'get_mock_review_result',
                     'get_generated_mock_result', 'get_staged_review_result', 'run_review', 'write_file'):
            for args in (ACTUAL_ARGS, MOCK_ARGS, server.STAGED_IDENTITY,
                         {**ACTUAL_ARGS, 'path': '/PRIVATE_CANARY'}, {}, {'run_id': True}):
                messages.append(request('tools/call', {'name': name, 'arguments': args}))
        for method in ('resources/read', 'tasks/list', 'shutdown', 'unknown'):
            messages.append(request(method))
        wire = frames(messages) + b'not JSON\n' + b'x' * 16385 + b'\n' + frames([request('ping')])
        responses = []
        for raw in (self.before, self.after):
            self.script.write_bytes(raw)
            process = subprocess.run([sys.executable, '-B', str(self.script), '--approved-snapshot-only'],
                                     input=wire, capture_output=True, timeout=5)
            self.assertEqual(process.returncode, 0)
            self.assertEqual(process.stderr, b'')
            responses.append(process.stdout)
        self.assertEqual(responses[0], responses[1])

    def test_existing_approved_stdio_survives_atomic_script_change_and_cold_start_matches(self):
        def observations(client):
            values = [client.call('tools/list')['result']]
            for name in ('get_review_status', 'get_review_result'):
                values.append(client.lookup(name, ACTUAL_ARGS)['result'])
            for name in ('get_staged_review_result', 'get_mock_review_result', 'get_generated_mock_result'):
                values.append(client.lookup(name, server.STAGED_IDENTITY)['error'])
            return values
        with Client(self.script, approved_only=True) as running:
            running.initialize()
            pid = running.process.pid
            before = observations(running)
            replacement = self.root / 'server.py.pending'
            replacement.write_bytes(self.after)
            replacement.replace(self.script)
            self.assertEqual(observations(running), before)
            self.assertEqual(running.process.pid, pid)
            self.assertIsNone(running.process.poll())
            with Client(self.script, approved_only=True) as fresh:
                fresh.initialize()
                self.assertEqual(observations(fresh), before)


if __name__ == '__main__':
    unittest.main()
