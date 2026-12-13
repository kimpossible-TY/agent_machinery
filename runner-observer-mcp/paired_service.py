"""One private local instance per independently enrolled recipient. No remote read tools."""
import fcntl
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading
import time

from paired_events import PairedEvents
from dots_webhook import post
from approval_relay import MAX_BODY
from dots_gateway import read_body
from mcp_stdio import decode_json
from reader import Reader
from server import load_config

ROOT = Path.cwd()


def private(name):
    p = ROOT / name
    st = p.stat()
    if p.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
        raise ValueError('insecure private file')
    return p


class Vault:
    def __init__(self, key, scope):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self.box = AESGCM(key)
        self.scope = scope.encode()

    def seal(self, sid, raw):
        nonce = secrets.token_bytes(12)
        return nonce + self.box.encrypt(nonce, raw, self.scope + sid.encode())

    def open(self, sid, data):
        return self.box.decrypt(data[:12], data[12:], self.scope + sid.encode())


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.connection.settimeout(8)
        hdr = self.headers.get_all('X-Runner-Link', [])
        if (self.path != '/mcp' or self.headers.get('Origin') or len(hdr) != 1
                or not hmac.compare_digest(hdr[0].encode(), self.server.link.encode())):
            self.send_error(403)
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            types = self.headers.get_all("Content-Type", [])
            if len(lengths) != 1 or len(types) != 1 or "Transfer-Encoding" in self.headers:
                raise ValueError
            obj = decode_json(read_body(self.rfile, lengths[0], types[0], MAX_BODY))
            reply = self.server.agent.rpc(obj)
            raw = json.dumps(reply).encode() if reply is not None else b''
        except Exception:
            self.send_error(400)
            return
        self.send_response(200 if raw else 202)
        self.send_header('Content-Type','application/json')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length',str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class PrivateHTTP(ThreadingHTTPServer):
    def handle_error(self, *args):
        pass


def agent():
    config = json.loads(private('policy.json').read_text())
    owner, tunnel = config['agent'],config['tunnel']
    vault = Vault(private('seal.key').read_bytes(),owner+'|'+tunnel)
    reader = Reader(load_config([],environ=config['observer']))
    return PairedEvents(ROOT,owner,tunnel,reader,vault,post),tunnel


def report(app):
    bound = app.bound()
    with app.lock() as db:
        row = db.execute('SELECT expires FROM subscription').fetchone()
        print(json.dumps(dict(agent=app.agent, enabled=app.live(), paired=bound is not None,
            expires=row[0] if row else None,
            unexpired_deliveries=db.execute('SELECT count(*) FROM deliveries WHERE expires>?',
                                             (time.time(),)).fetchone()[0])))


def run(app,tunnel):
    lock = open('process.lock','a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    token = private('runtime.key')
    with PrivateHTTP(('127.0.0.1',0), Handler) as server:
        server.agent = app
        server.link = secrets.token_hex(32)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        cmd = [str(Path.home()/'.local/bin/tunnel-client'),'run','--control-plane.tunnel-id',tunnel,
            '--control-plane.api-key','file:'+str(token),'--health.listen-addr','127.0.0.1:0',
            '--health.url-file',str(ROOT/'health.url'),'--mcp.server-url',
            f'http://127.0.0.1:{server.server_port}/mcp','--mcp.oauth-discovery=disabled',
            '--mcp.extra-headers','X-Runner-Link: env:RUNNER_LINK',
            '--mcp.discovery-extra-headers','X-Runner-Link: env:RUNNER_LINK']
        env={'HOME':str(ROOT),'PATH':'/usr/bin:/bin','RUNNER_LINK':server.link}
        stop = threading.Event()
        signal.signal(signal.SIGTERM,lambda *_: stop.set())
        with subprocess.Popen(cmd,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                while proc.poll() is None and not stop.is_set():
                    try:
                        app.tick()
                        health='ok'
                    except Exception:
                        health='unavailable'
                    (ROOT/'scan').write_text(f'{int(time.time())} {health}')
                    stop.wait(12)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                server.shutdown()


def main(op):
    os.umask(0o077)
    if ROOT.stat().st_uid != os.getuid() or ROOT.stat().st_mode & 0o077:
        raise ValueError
    app,tunnel=agent()
    if op=='run':
        return run(app,tunnel)
    if op=='enroll':
        with app.lock():
            (ROOT/'enroll').touch()
    elif op=='probe':
        print(app.probe())
    elif op=='confirm':
        app.confirm(input().strip())
    elif op=='enable':
        with app.lock() as db:
            if app._bound(db) is None:
                raise ValueError
            (ROOT/'enabled').touch()
    elif op=='revoke':
        with app.lock() as db:
            for name in ('enabled','enroll'):
                (ROOT/name).unlink(missing_ok=True)
            db.execute('DELETE FROM pairing')
            db.execute('DELETE FROM subscription')
    elif op!='status':
        raise ValueError
    report(app)


if __name__=='__main__':
    try:
        main(sys.argv[1])
    except Exception as exc:
        sys.exit(type(exc).__name__)
