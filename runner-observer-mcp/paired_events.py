"""Event-only transport. Only a local operator may bind a verified delivery to a recipient."""
from hashlib import sha256
import hmac
import json
from pathlib import Path
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

from approval_relay import Relay, encode, NAME, FILTER
from dispatch import dispatch
from dots_webhook import signed_request, target, signing_key
from dots_gateway import iso
from mcp_stdio import decode_json
from relay_client import MacPublisher
from server import _error


class PairedEvents(Relay):
    def __init__(self, root, agent, tunnel, reader, vault, send, clock=time.time):
        if (not re.fullmatch('[a-z][a-z0-9-]{0,31}', agent)
                or reader.config.project != FILTER['project'] or not tunnel):
            raise ValueError('invalid recipient')
        self.root = Path(root)
        if (self.root.is_symlink() or self.root.stat().st_uid != os.getuid()
                or self.root.stat().st_mode & 0o077 or (self.root/'events.db').is_symlink()):
            raise ValueError('private per-agent directory required')
        self.agent = agent
        self.reader = reader
        self.guard = threading.RLock()
        self.binding = encode([agent, tunnel, reader._source_key(), NAME, FILTER])
        super().__init__(self.root / 'events.db', vault, 'unset.invalid', send,
                         lambda identity: identity == self.agent and self.live(), clock, principal=agent)
        with self.lock() as db:
            db.execute('CREATE TABLE IF NOT EXISTS scope (slot INTEGER PRIMARY KEY, binding BLOB)')
            db.execute('INSERT OR IGNORE INTO scope VALUES(1,?)',(self.binding,))
            if db.execute('SELECT binding FROM scope WHERE slot=1').fetchone()[0] != self.binding:
                raise ValueError('separate state required')
            db.execute('''CREATE TABLE IF NOT EXISTS pairing
                (slot INTEGER PRIMARY KEY, pin TEXT, marker TEXT, deadline REAL, since REAL)''')

    def active_sub(self, db):
        row = db.execute('SELECT * FROM subscription WHERE expires>?',(self.clock(),)).fetchone()
        if not row:
            db.execute('DELETE FROM subscription')
            db.execute('DELETE FROM pairing')
            return None
        return decode_json(self.vault.open(row['sid'], row['sealed']))

    def pin(self, sub):
        return sha256(self.binding + encode([sub['id'],sub['url'],sub['secret']])).hexdigest()

    def live(self):
        return ((self.root/'enabled').is_file() and not (self.root/'enabled').is_symlink()
                and self.reader._source_key() == json.loads(self.binding)[2])

    def rpc(self, request):
        if not isinstance(request,dict) or not isinstance(request.get('params',{}),dict):
            return _error(None,-32600,'invalid_request')
        method = request.get('method')
        if method not in ('initialize','ping','notifications/initialized','tools/list',
                          'events/list','events/subscribe','events/unsubscribe'):
            return _error(request.get('id'), -32601, 'method_not_found')
        with self.guard:
            params = dict(request.get('params') or {})
            params.pop('_meta',None)
            return super().rpc(dict(request,params=params))

    def subscribe(self, params, remove):
        delivery = params.get('delivery')
        if (not isinstance(delivery,dict) or params.get('name') != NAME or params.get('arguments') != FILTER
                or delivery.get('mode') != 'webhook' or not isinstance(delivery.get('url'),str)):
            raise ValueError
        if not remove:
            signing_key(delivery.get('secret'))
        url = delivery['url']
        host = urlsplit(url).hostname
        if not host or not any(host == d or host.endswith('.'+d) for d in ('chatgpt.com','openai.com')):
            raise ValueError
        target(url,host)
        rotated = False
        with self.lock() as db:
            sub = self.active_sub(db)
            if sub:
                if url != sub['url']:
                    raise ValueError
                if not remove and not hmac.compare_digest(delivery['secret'],sub['secret']):
                    rotated = True
                    db.execute('DELETE FROM pairing')
                    db.execute('DELETE FROM subscription')
            elif not remove:
                arm = self.root/'enroll'
                if not arm.is_file() or arm.is_symlink() or not 0 <= self.clock()-arm.stat().st_mtime < 600:
                    raise ValueError
        if rotated:
            raise ValueError
        self.host = host
        reply = super().subscribe(params,remove)
        if remove or not sub:
            (self.root/'enroll').unlink(missing_ok=True)
            with self.lock() as db:
                db.execute('DELETE FROM pairing')
        return reply

    def probe(self):
        with self.guard, self.lock() as db:
            sub = self.active_sub(db)
            if not sub or db.execute('SELECT 1 FROM pairing WHERE since IS NOT NULL').fetchone():
                raise ValueError
            marker = 'pair-' + secrets.token_hex(12)
            now = int(self.clock())
            eid = 'evt_' + secrets.token_hex(24)
            body = dict(eventId=eid,timestamp=iso(now),cursor=None,name=NAME,
                        data=dict(run_id=marker,occurrence=secrets.token_urlsafe(32)))
            raw, headers = signed_request(sub,body,eid,now)
            status,_ = self.send(urlsplit(sub['url']).hostname,sub['url'],raw,headers)
            if not 200 <= status < 300:
                raise OSError
            db.execute('INSERT OR REPLACE INTO pairing VALUES(1,?,?,?,NULL)',
                       (self.pin(sub),marker,now+300))
            return status

    def confirm(self, observed):
        with self.guard, self.lock() as db:
            sub = self.active_sub(db)
            row = db.execute('SELECT * FROM pairing').fetchone()
            if (not sub or not row or row['since'] is not None or row['deadline'] <= self.clock()
                    or not hmac.compare_digest(row['marker'],observed)
                    or not hmac.compare_digest(row['pin'],self.pin(sub))):
                raise ValueError
            db.execute('UPDATE pairing SET since=?,marker=NULL',(self.clock(),))

    def bound(self):
        with self.lock() as db:
            sub = self.active_sub(db)
            row = db.execute('SELECT * FROM pairing WHERE since IS NOT NULL').fetchone()
            if sub and row and hmac.compare_digest(row['pin'],self.pin(sub)):
                self.host = urlsplit(sub['url']).hostname
                return row['since']
            return None

    def publish(self, raw, headers):
        with self.guard:
            since = self.bound()
            at = headers['X-Runner-Occurred']
            if since is not None and int(at) >= since and self.live():
                return self.ingest(decode_json(raw),at)

    def tick(self):
        with self.guard:
            if not self.live() or self.bound() is None:
                return
        dispatch(self.reader,(MacPublisher(self.reader,self.publish,self.clock),))
