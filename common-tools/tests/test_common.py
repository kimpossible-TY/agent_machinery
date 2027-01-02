import contextlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('common_tools', ROOT/'common_tools.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)


class CommonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def call(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = m.main(list(args))
        return code, json.loads(out.getvalue())

    def put(self, name, text):
        p = self.root/name; p.write_text(text); return str(p)

    def repo(self):
        def git(*args):
            return subprocess.check_output(['git','-C',str(self.root),*args],stderr=subprocess.DEVNULL).decode().strip()
        git('init'); git('config','user.name','Test'); git('config','user.email','test@example.invalid')
        self.put('file.txt','original\n'); git('add','file.txt'); git('commit','-m','fixture')
        return git, git('rev-parse','HEAD')

    def test_catalog_cli(self):
        p = subprocess.run([str(ROOT/'bin/omb-common'),'catalog'],capture_output=True,text=True)
        self.assertEqual(p.returncode, 0)
        catalog = json.loads(p.stdout)
        self.assertEqual(catalog['tool_version'], m.VERSION)
        self.assertEqual(catalog['result']['version'], (ROOT / 'VERSION').read_text().strip())
        self.assertEqual(catalog['result']['version'], m.VERSION)
        tools = {tool['name']: tool for tool in catalog['result']['existing_tools']}
        self.assertEqual(tools['Semantic Acceptance Coverage']['entrypoint'],
                         '$AGENT_MACHINERY_ROOT/runner/bin/omb-runner acceptance-coverage')
        self.assertNotIn('acceptance-coverage', catalog['result']['commands'])
        self.assertEqual(
            tools['EGM Search']['entrypoint'],
            '$AGENT_MACHINERY_ROOT/runner/bin/omb-runner egm-search',
        )

    def test_clean_repo_and_mismatch(self):
        git, sha = self.repo()
        code, r = self.call('repo-status','--repo',str(self.root),'--revision',sha)
        self.assertEqual(code,0); self.assertFalse(r['result']['dirty'])
        self.put('file.txt','changed'); git('add','.'); git('commit','-m','second')
        code, r = self.call('repo-status','--repo',str(self.root),'--revision',sha)
        self.assertEqual(code,1); self.assertFalse(r['result']['revision_matches'])

    def test_dirty_is_not_failure(self):
        self.repo(); self.put('new\nfile','new')
        code,r = self.call('repo-status','--repo',str(self.root))
        self.assertEqual(code,0); self.assertTrue(r['result']['dirty'])
        self.assertEqual(r['result']['changes'][0]['path'],'new\nfile')

    def test_rename_and_detached(self):
        git, sha = self.repo(); git('mv','file.txt','renamed.txt')
        code,r = self.call('repo-status','--repo',str(self.root))
        self.assertEqual(r['result']['changes'][0]['original_path'],'file.txt')
        git('reset','--hard',sha); git('checkout','--detach',sha)
        self.assertEqual(self.call('repo-status','--repo',str(self.root))[1]['result']['branch'],'HEAD')

    def test_subfolder_rejected(self):
        self.repo(); (self.root/'sub').mkdir()
        self.assertEqual(self.call('repo-status','--repo',str(self.root/'sub'))[0],2)

    def test_verify_bytes_and_mismatch(self):
        git,sha = self.repo(); args=('verify-files','--repo',str(self.root),'--revision',sha,'--path','file.txt')
        self.assertEqual(self.call(*args)[0],0)
        self.put('file.txt','changed')
        self.assertEqual(self.call(*args)[0],1)
        self.assertEqual((self.root/'file.txt').read_text(),'changed')

    def test_verify_bytes_is_bound_to_requested_commit(self):
        git, sha = self.repo()
        self.put('file.txt', 'replacement')
        git('commit', '-am', 'later edit')
        git('replace', sha, git('rev-parse', 'HEAD'))
        args = ('verify-files', '--repo', str(self.root), '--revision', sha, '--path', 'file.txt')
        self.assertEqual(self.call(*args)[0], 1)
        self.put('file.txt', 'original\n')
        self.assertEqual(self.call(*args)[0], 0)

    def test_git_preserves_literal_worktree_and_file_names(self):
        original = self.root
        for name, filename in (('with space ', 'file.txt'), ('other', ':draft.txt')):
            with self.subTest(root=name, path=filename):
                self.root = original / name
                self.root.mkdir()
                git, sha = self.repo()
                if filename != 'file.txt':
                    self.put(filename, 'literal path')
                    git('--literal-pathspecs', 'add', '--', filename)
                    git('commit', '-m', 'literal path')
                    sha = git('rev-parse', 'HEAD')
                self.assertEqual(self.call('repo-status', '--repo', str(self.root))[0], 0)
                args = ('verify-files', '--repo', str(self.root), '--revision', sha, '--path', filename)
                self.assertEqual(self.call(*args)[0], 0)
                self.put(filename, 'changed')
                self.assertEqual(self.call(*args)[0], 1)

    def test_missing_and_traversal_files_rejected(self):
        _,sha = self.repo()
        for path in ['missing','../file.txt','/etc/passwd','./file.txt']:
            self.assertEqual(self.call('verify-files','--repo',str(self.root),'--revision',sha,'--path',path)[0],2)

    def test_symlink_rejected(self):
        _,sha = self.repo(); (self.root/'file.txt').unlink(); (self.root/'file.txt').symlink_to('/etc/hosts')
        self.assertEqual(self.call('verify-files','--repo',str(self.root),'--revision',sha,'--path','file.txt')[0],2)

    def test_revision_option_not_executed(self):
        self.repo()
        self.assertEqual(self.call('repo-status','--repo',str(self.root),'--revision=--help')[0],2)

    def test_json_pointer_and_expected(self):
        src=self.put('state.json','{"task_id":"t","a/b":{"~":[1,true]}}')
        exp=self.put('expected.json','{"/task_id":"t","/a~1b/~0/1":true}')
        code,r=self.call('json-check','--file',src,'--expect',exp,'--select','/task_id')
        self.assertEqual(code,0); self.assertEqual(r['result']['selected'],{'/task_id':'t'})

    def test_json_check_exact_decimal_comparison_and_selection(self):
        from decimal import Decimal
        value = '0.10000000000000001'
        src = self.put('actual.json', '{"v":[0.1,{"n":' + value + '}],"small":1e-400,"large":9007199254740992.0}')
        for expected, rc in (
            ('{"/v/0":' + value + '}', 1),
            ('{"/v":[0.1,{"n":0.1}]}', 1),
            ('{"/small":0.0}', 1),
            ('{"/large":9007199254740993.0}', 1),
            ('{"/v":[1e-1,{"n":' + value + '0}],"/small":10e-401}', 0),
        ):
            with self.subTest(expected=expected):
                exp = self.put('expected.json', expected)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = m.main(['json-check', '--file', src, '--expect', exp, '--select', '/v'])
                self.assertEqual(code, rc)
                report = json.loads(out.getvalue(), parse_float=Decimal)['result']
                self.assertEqual(report['selected']['/v'][1]['n'], Decimal(value))
                self.assertEqual(all(c['matches'] for c in report['checks']), rc == 0)

    def test_json_missing_and_type_mismatch(self):
        src=self.put('state.json','{"value":true}')
        for expected in ['{"/value":1}','{"/missing":null}']:
            exp=self.put('expected.json',expected)
            self.assertEqual(self.call('json-check','--file',src,'--expect',exp)[0],1)

    def test_bad_json_rejected(self):
        for text in ['{"a":1,"a":2}','{"a":NaN}','not-json']:
            src=self.put('state.json',text)
            self.assertEqual(self.call('json-check','--file',src,'--select','/a')[0],2)

    def test_bad_pointer_and_no_selection(self):
        src=self.put('state.json','{"a":[1]}')
        for p in ['a','/a/01','/a/~2']:
            self.assertEqual(self.call('json-check','--file',src,'--select',p)[0],2)
        self.assertEqual(self.call('json-check','--file',src)[0],2)

    def test_size_limit(self):
        p=self.put('large','abc')
        with self.assertRaises(m.ToolError): m.read_bytes(p,2)

    def test_fifo_rejected_without_blocking(self):
        path=self.root/'fifo'; os.mkfifo(path)
        with self.assertRaises(m.ToolError): m.read_bytes(path)

    def test_success_log_needs_exit_code(self):
        path=self.put('tests.log','test_one ... ok\n\nRan 2 tests in 0.01s\n\nOK (skipped=1)\n')
        args=('test-log','--file',path,'--format','unittest')
        self.assertEqual(self.call(*args)[1]['result']['test_status'],'unverified')
        code,r=self.call(*args,'--exit-code','0')
        self.assertEqual(code,0); self.assertEqual(r['result']['counts']['skipped'],1)
        self.assertEqual(self.call(*args,'--exit-code','1')[1]['result']['test_status'],'failed')

    def test_unittest_fixture_skip_and_passing_test(self):
        class OptionalSuite(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise unittest.SkipTest('optional dependency')

            def test_optional(self):
                self.fail('class should have been skipped')

        class Regular(unittest.TestCase):
            def test_ok(self):
                pass

            @unittest.skip('not applicable')
            def test_skip(self):
                pass

        for verbosity in (0, 1, 2):
            for name in ('test_ok', 'test_skip'):
                with self.subTest(verbosity=verbosity, name=name):
                    stream = io.StringIO()
                    suite = unittest.TestSuite([OptionalSuite('test_optional'), Regular(name)])
                    result = unittest.TextTestRunner(stream=stream, verbosity=verbosity).run(suite)
                    self.assertTrue(result.wasSuccessful())
                    p = self.put('serial.log', stream.getvalue())
                    code, output = self.call('test-log', '--format', 'unittest', '--file', p, '--exit-code', '0')
                    if name == 'test_ok' and verbosity:
                        self.assertEqual(code, 0, stream.getvalue())
                        self.assertEqual(output['result']['test_skips'], 0)
                        self.assertEqual(output['result']['counts']['skipped'], 1)
                    else:
                        self.assertEqual(code, 1)
                        self.assertEqual(output['result']['test_status'], 'unverified')

    def test_unittest_parallel_test_skips_metadata(self):
        body = ('unittest-test-skips=0\n' + '-' * 70 + '\n'
                'Ran 1 test in 0.1s\n\nOK (skipped=1)\n')
        path = self.put('tests.log', body)
        code, r = self.call('test-log', '--file', path, '--format', 'unittest', '--exit-code', '0')
        self.assertEqual(code, 0)
        self.assertEqual(r['result']['test_status'], 'passed')
        self.assertEqual(r['result']['counts']['skipped'], 1)
        self.assertEqual(r['result']['test_skips'], 0)
        for metadata in ('unittest-test-skips=1', 'unittest-test-skips=2'):
            bad = self.put('tests.log', body.replace('unittest-test-skips=0', metadata))
            self.assertNotEqual(self.call('test-log', '--file', bad, '--format', 'unittest',
                                          '--exit-code', '0')[0], 0)

    def test_malformed_parallel_summary_cannot_become_serial_success(self):
        marker = 'unittest-test-skips=0\n'
        summary = '-' * 70 + '\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n'
        args = ('test-log', '--format', 'unittest', '--exit-code', '0', '--file')
        for prefix in (marker, ''):
            good = self.put('tests.log', (prefix + summary).replace('\n', '\r\n'))
            code, data = self.call(*args, good)
            self.assertEqual(code, 0)
            self.assertEqual('test_skips' in data['result'], bool(prefix))
        for malformed in ('unittest-test-skips=x\n', 'unittest-test-skips=-1\n',
                          'unittest-test-skips=01\n', 'unittest-test-skips=' + '9'*5000 + '\n',
                          ' ' + marker, marker + marker, marker + 'other\n', marker + '\n',
                          'worker 1: 1 tests at deadbeef\n'):
            with self.subTest(prefix=malformed[:60]):
                bad = self.put('tests.log', malformed + summary)
                self.assertEqual(self.call(*args, bad)[1]['result']['test_status'], 'unverified')
        for field in ('skipped=x', 'skipped=1, skipped=0', 'errors=-1'):
            bad = self.put('tests.log', marker + summary.replace('skipped=1', field))
            self.assertNotEqual(self.call(*args, bad)[0], 0)

    def test_bad_or_multiple_logs_never_pass(self):
        good='Ran 1 test in 0.1s\n\nOK\n'
        for text in ['OK\n',good+'unfinished',good+good,'Ran 1 test in 0.1s\n\nOK (skipped=1)\n','Ran 1 test in 0.1s\n\nOK (errors=1)\n','Ran 0 tests in 0.1s\n\nOK\n','Ran 2 tests in 0.1s\n\nFAILED (errors=1)\n']:
            path=self.put('tests.log',text)
            self.assertNotEqual(self.call('test-log','--file',path,'--format','unittest','--exit-code','0')[0],0)

    def test_disallowed_urls(self):
        for url in ['https://example.com/api/state','http://localhost:80/api/state','http://127.0.0.1:8769/api/delete','http://127.0.0.1:8769/api/state?token=x']:
            self.assertEqual(self.call('json-check','--url',url,'--select','/ok')[0],2)

    def test_local_http_and_redirect_refusal(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/api/health':
                    self.send_response(302); self.send_header('Location','http://example.invalid/api/state'); self.end_headers()
                else:
                    self.send_response(200); self.end_headers(); self.wfile.write(b'{"revision":"r"}')
            def log_message(self,*args): pass
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            base='http://127.0.0.1:'+str(server.server_port)
            self.assertEqual(self.call('json-check','--url',base+'/api/state','--select','/revision')[0],0)
            self.assertEqual(self.call('json-check','--url',base+'/api/health','--select','/revision')[0],2)
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_planner_delegation_preserves_exit_and_payload(self):
        result=(2,b'{"status":"error","error":"fixture refused"}')
        with patch.object(m,'capture',return_value=result) as mocked:
            code,r=self.call('pm-packet','--plan','p','--handoff','h','--results','r')
            self.assertEqual(code,1); self.assertEqual(r['result']['exit_code'],2)
            self.assertEqual(mocked.call_args.args[0],[str(m.PLANNER),'pm-packet','--plan','p','--handoff','h','--results','r'])

    def test_vitest_log_parsing(self):
        good = (
            '\x1b[32m RUN \x1b[39m v3.2.4 /tmp/repo\n\n'
            ' ✓ src/a.test.ts (12 tests) 5ms\n\n'
            ' Test Files  1 passed (1)\n'
            '      Tests  12 passed (12)\n'
            '   Start at  21:08:41\n'
            '   Duration  817ms (transform 10ms)\n'
        )
        p = self.put('vitest.log', good)
        self.assertEqual(self.call('test-log', '--file', p, '--format', 'vitest')[1]['result']['test_status'], 'unverified')
        code, r = self.call('test-log', '--file', p, '--format', 'vitest', '--exit-code', '0')
        self.assertEqual(code, 0)
        self.assertEqual(r['result']['test_status'], 'passed')
        self.assertEqual(r['result']['tests'], 12)
        self.assertEqual(r['result']['counts'], {'passed': 12})

        with_warn = self.put(
            'vitest-warn.log',
            good + '\n(node:12234) [DEP0205] DeprecationWarning: `module.register()` is deprecated.\n'
            '(Use `node --trace-deprecation ...` to show where the warning was created)\n',
        )
        code, r = self.call('test-log', '--file', with_warn, '--format', 'vitest', '--exit-code', '0')
        self.assertEqual(code, 0)
        self.assertEqual(r['result']['test_status'], 'passed')

        failed = (
            ' Test Files  1 failed (1)\n'
            '      Tests  1 failed | 2 passed (3)\n'
            '   Start at  21:08:41\n'
            '   Duration  500ms\n'
        )
        pf = self.put('vitest-fail.log', failed)
        code, r = self.call('test-log', '--file', pf, '--format', 'vitest', '--exit-code', '1')
        self.assertEqual(code, 1)
        self.assertEqual(r['result']['test_status'], 'failed')

        for bad_text in [
            ' Test Files  0 passed (0)\n      Tests  0 passed (0)\n   Start at  21:08:41\n   Duration  10ms\n',
            ' Test Files  1 skipped (1)\n      Tests  3 skipped (3)\n   Start at  21:08:41\n   Duration  10ms\n',
            good + 'unexpected trailing output\n',
            good + '\n' + good,
        ]:
            pb = self.put('vitest-bad.log', bad_text)
            code, r = self.call('test-log', '--file', pb, '--format', 'vitest', '--exit-code', '0')
            self.assertNotEqual(code, 0)
            self.assertEqual(r['result']['test_status'], 'unverified')

    def test_js_log_requires_consistent_counts_and_handles_crlf(self):
        node = ('# tests 3\n# suites 0\n# pass 1\n# fail 0\n# cancelled 0\n'
                '# skipped 1\n# todo 1\n# duration_ms 8.1\n')
        vitest = (' Test Files  1 passed (1)\n      Tests  1 passed | 1 skipped | 1 todo (3)\n'
                  '   Start at  21:08:41\n   Duration  500ms\n')
        for fmt, body, invalid in (
            ('node-test', node, [node.replace('tests 3', 'tests 9'), node.replace('pass 1', 'pass 2'),
                                 node.replace('8.1', '..'), node.replace('8.1', '8.')]),
            ('vitest', vitest, [vitest.replace('(3)', '(4)'), vitest.replace('(1)', '(0)'),
                                vitest.replace('1 passed (1)', '1 skipped (1)'),
                                vitest.replace('1 todo', '1 passed'),
                                vitest.replace('1 todo', '1 unknown'),
                                vitest.replace('   Start at', '   Errors  incomplete\n   Start at')]),
        ):
            crlf = body.replace('\n', '\r\n')
            for value, want in [(body, 'passed'), (crlf, 'passed'), (crlf + body, 'unverified'),
                                *[(bad, 'unverified') for bad in invalid]]:
                with self.subTest(fmt=fmt, value=value):
                    p = self.put('js.log', value)
                    rc, report = self.call('test-log', '--file', p, '--format', fmt, '--exit-code', '0')
                    self.assertEqual(report['result']['test_status'], want)
                    self.assertEqual(rc, 0 if want == 'passed' else 1)

    def test_node_test_log_parsing(self):
        spec_ok = (
            '✔ works (0.5ms)\n'
            'ℹ tests 5\n'
            'ℹ suites 1\n'
            'ℹ pass 4\n'
            'ℹ fail 0\n'
            'ℹ cancelled 0\n'
            'ℹ skipped 1\n'
            'ℹ todo 0\n'
            'ℹ duration_ms 12.34\n'
        )
        p = self.put('node.log', spec_ok)
        self.assertEqual(self.call('test-log', '--file', p, '--format', 'node-test')[1]['result']['test_status'], 'unverified')
        code, r = self.call('test-log', '--file', p, '--format', 'node-test', '--exit-code', '0')
        self.assertEqual(code, 0)
        self.assertEqual(r['result']['test_status'], 'passed')
        self.assertEqual(r['result']['tests'], 5)
        self.assertEqual(r['result']['counts']['skipped'], 1)

        tap_ok = (
            'TAP version 13\n'
            '# tests 2\n'
            '# suites 0\n'
            '# pass 2\n'
            '# fail 0\n'
            '# cancelled 0\n'
            '# skipped 0\n'
            '# todo 0\n'
            '# duration_ms 8.1\n'
        )
        pt = self.put('node-tap.log', tap_ok)
        code, r = self.call('test-log', '--file', pt, '--format', 'node-test', '--exit-code', '0')
        self.assertEqual(code, 0)
        self.assertEqual(r['result']['test_status'], 'passed')

        for bad_fail, ec in [
            (spec_ok.replace('ℹ fail 0', 'ℹ fail 1').replace('ℹ pass 4', 'ℹ pass 3'), '1'),
            (spec_ok.replace('ℹ cancelled 0', 'ℹ cancelled 1').replace('ℹ pass 4', 'ℹ pass 3'), '1'),
        ]:
            pf = self.put('node-fail.log', bad_fail)
            code, r = self.call('test-log', '--file', pf, '--format', 'node-test', '--exit-code', ec)
            self.assertEqual(code, 1)
            self.assertEqual(r['result']['test_status'], 'failed')

        for bad_unverified in [
            spec_ok.replace('ℹ tests 5', 'ℹ tests 0').replace('ℹ pass 4', 'ℹ pass 0').replace('ℹ skipped 1', 'ℹ skipped 0'),
            spec_ok.replace('ℹ tests 5', 'ℹ tests 2').replace('ℹ pass 4', 'ℹ pass 0').replace('ℹ skipped 1', 'ℹ skipped 2'),
            spec_ok + '\n' + spec_ok,
        ]:
            pu = self.put('node-unv.log', bad_unverified)
            code, r = self.call('test-log', '--file', pu, '--format', 'node-test', '--exit-code', '0')
            self.assertNotEqual(code, 0)
            self.assertEqual(r['result']['test_status'], 'unverified')


if __name__=='__main__': unittest.main()
