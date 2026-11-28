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
        self.assertEqual(p.returncode,0); self.assertEqual(json.loads(p.stdout)['tool_version'],m.VERSION)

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


if __name__=='__main__': unittest.main()
