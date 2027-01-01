"""Event-only transport. Only a local operator may bind a verified delivery to a recipient."""
from contextlib import contextmanager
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
from dots_webhook import signed_request, target
from dots_gateway import iso, validate_subscription
from mcp_stdio import decode_json
from relay_client import MacPublisher
from reader import ObserverError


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
        self._pairing_ready = False
        super().__init__(self.root / 'events.db', vault, 'unset.invalid', send,
                         lambda identity: identity == self.agent and self.live(), clock, principal=agent)
        with self.lock() as db:
            db.execute('CREATE TABLE IF NOT EXISTS scope (slot INTEGER PRIMARY KEY, binding BLOB)')
            db.execute('INSERT OR IGNORE INTO scope VALUES(1,?)',(self.binding,))
            if db.execute('SELECT binding FROM scope WHERE slot=1').fetchone()[0] != self.binding:
                raise ValueError('separate state required')
            db.execute('''CREATE TABLE IF NOT EXISTS pairing
                (slot INTEGER PRIMARY KEY, pin TEXT, marker TEXT, deadline REAL, since REAL)''')

            if "confirmed_seq" not in {row["name"] for row in db.execute("PRAGMA table_info(pairing)")}:
                db.execute("ALTER TABLE pairing ADD COLUMN confirmed_seq INTEGER")
        self._pairing_ready = True

    @contextmanager
    def lock(self):
        with super().lock() as db:
            yield db
            # Relay.ingest also deletes the subscription on expiry or HTTP 410.
            if self._pairing_ready and db.execute('SELECT 1 FROM subscription').fetchone() is None:
                self._clear_pairing(db)

    def _clear_pairing(self, db):
        (self.root/'enabled').unlink(missing_ok=True)
        db.execute('DELETE FROM pairing')

    def active_sub(self, db):
        row = db.execute('SELECT * FROM subscription WHERE expires>?',(self.clock(),)).fetchone()
        if not row:
            self._clear_pairing(db)
            db.execute('DELETE FROM subscription')
            return None
        return dict(decode_json(self.vault.open(row['sid'], row['sealed'])), expires=row['expires'])

    def pin(self, sub):
        return sha256(self.binding + encode([sub['id'],sub['url'],sub['secret']])).hexdigest()

    def live(self):
        return ((self.root/'enabled').is_file() and not (self.root/'enabled').is_symlink()
                and self.reader._source_key() == json.loads(self.binding)[2])

    def rpc(self, request):
        with self.guard:
            return super().rpc(request)

    def subscribe(self, params, remove):
        delivery, ttl = validate_subscription(params, remove)
        url = delivery['url']
        host = urlsplit(url).hostname
        if not host or not any(host == d or host.endswith('.'+d) for d in ('chatgpt.com','openai.com')):
            raise ValueError
        target(url,host)
        arm = self.root/'enroll'
        with self.lock() as db:
            sub = self.active_sub(db)
            if sub and url != sub['url']:
                raise ValueError
            if sub and not remove and not hmac.compare_digest(delivery['secret'],sub['secret']):
                db.execute('DELETE FROM subscription')
            elif (remove or sub or (arm.is_file() and not arm.is_symlink()
                                    and 0 <= self.clock()-arm.stat().st_mtime < 600)):
                self.host = host
                reply = self._subscribe(db, delivery, ttl, remove)
                if remove or not sub:
                    arm.unlink(missing_ok=True)
                # A renewal may wait on a challenge. It cannot carry consent
                # across a gap in coverage even if it started before expiry.
                if remove or not sub or self.clock() < sub['expires']:
                    return reply
                db.execute('DELETE FROM subscription')
        # Commit expiry or key-change invalidation even when rejecting the request.
        raise ValueError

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
            db.execute('INSERT OR REPLACE INTO pairing(slot,pin,marker,deadline,since) VALUES(1,?,?,?,NULL)',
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
            watermark = self.reader.transition_watermark()
            # A pending pairing can predate cleanup of an older enable file.
            (self.root/'enabled').unlink(missing_ok=True)
            db.execute('UPDATE pairing SET since=?,confirmed_seq=?,marker=NULL', (self.clock(), watermark))

    def bound(self):
        with self.lock() as db:
            return self._bound(db)

    def _bound(self, db):
        sub = self.active_sub(db)
        row = db.execute('SELECT * FROM pairing WHERE since IS NOT NULL').fetchone()
        if sub and row and hmac.compare_digest(row['pin'],self.pin(sub)):
            self.host = urlsplit(sub['url']).hostname
            return row['since']
        return None

    def accepts_delivery(self, db, data, at):
        # Check the current binding under the same lock as the actual send.
        since = self._bound(db)
        if since is None or not self.live():
            return False
        boundary = db.execute("SELECT confirmed_seq FROM pairing WHERE slot=1").fetchone()[0]
        if boundary is None:  # Existing pairings predate sequence tracking.
            return at >= since
        try:
            item = self.reader.get_run(FILTER["project"], data["run_id"])["item"]
        except ObserverError as exc:
            if exc.code == "not_found":
                return False
            raise
        seq = (item.get("pause") or {}).get("occurrence")
        return (type(seq) is int and seq > boundary
                and hmac.compare_digest(self.reader.event_id(seq), data["occurrence"]))

    def publish(self, raw, headers):
        with self.guard:
            return self.ingest(decode_json(raw), headers['X-Runner-Occurred'])

    def tick(self):
        with self.guard:
            if not self.live() or self.bound() is None:
                return
        dispatch(self.reader,(MacPublisher(self.reader,self.publish,self.clock),))
