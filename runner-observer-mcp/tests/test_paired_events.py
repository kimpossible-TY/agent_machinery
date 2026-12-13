import base64
import json
import os
import secrets
from test_observer import ObserverTestBase, NOW
from test_relay import MemoryVault
from paired_events import PairedEvents, NAME, FILTER, encode


class PairTests(ObserverTestBase):
    def test_invalid_http_body_never_reaches_rpc(self):
        import io
        from email.message import Message
        from unittest.mock import Mock
        from paired_service import Handler

        for lengths, mime, chunked in [(["3"], "application/json", False),
                                       (["2", "3"], "application/json", False),
                                       (["2"], "text/plain", False),
                                       (["2"], "application/json", True)]:
            with self.subTest(lengths=lengths, mime=mime, chunked=chunked):
                handler = Handler.__new__(Handler)
                handler.server = Mock(link="test")
                handler.connection = Mock()
                handler.path = "/mcp"
                handler.headers = Message()
                handler.headers["X-Runner-Link"] = "test"
                handler.headers["Content-Type"] = mime
                for length in lengths:
                    handler.headers["Content-Length"] = length
                if chunked:
                    handler.headers["Transfer-Encoding"] = "chunked"
                handler.rfile = io.BytesIO(b"{}")
                handler.send_error = Mock()
                handler.do_POST()
                handler.send_error.assert_called_once_with(400)
                handler.server.agent.rpc.assert_not_called()

    def test_notifications_do_not_dispatch_or_reply(self):
        for method in ("notifications/cancelled", "unknown", "events/subscribe"):
            message = dict(jsonrpc="2.0", method=method, params={})
            self.assertIsNone(self.app.rpc(message))

    def test_invalid_rpc_params_preserve_request_id(self):
        reply = self.call("events/list", 123)
        self.assertEqual(reply["id"], 1)
        self.assertEqual(reply["error"]["code"], -32602)

    def setUp(self):
        super().setUp()
        self.sent=[]
        self.vault=MemoryVault()
        self.rootdir=self.tmpdir/'supervisor'
        self.rootdir.mkdir(mode=0o700)
        self.app=self.make()
        self.params=dict(name=NAME,arguments=FILTER,delivery={'mode':'webhook',
            'url':'https://chatgpt.com/mock','secret':self.new()})
        (self.rootdir/'enabled').touch()

    def make(self,agent='supervisor',tunnel='first'):
        return PairedEvents(self.rootdir,agent,tunnel,self.reader(),self.vault,self.callback,self.clock.time)

    def new(self):
        return 'whsec_'+base64.b64encode(secrets.token_bytes(32)).decode()

    def callback(self,host,url,raw,headers):
        obj=json.loads(raw)
        if 'challenge' in obj:
            return 200,encode({'challenge':obj['challenge']})
        self.sent.append(obj['data'])
        return 200,b''

    def call(self,method,params=None):
        return self.app.rpc(dict(jsonrpc='2.0',method=method,id=1,params=params or self.params))

    def enroll(self):
        arm=self.rootdir/'enroll'
        arm.touch()
        os.utime(arm,(NOW,NOW))
        self.assertIn('result',self.call('events/subscribe'))
        self.app.probe()
        return self.sent.pop()['run_id']

    def test_refresh_holds_write_lock_from_authorization_through_update(self):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        self.app.confirm(self.enroll())
        update = self.app._subscribe

        def checked_update(db, *args):
            self.assertTrue(db.in_transaction)
            with closing(sqlite3.connect(self.app.path, timeout=0)) as other:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("DELETE FROM subscription")
            return update(db, *args)

        with patch.object(self.app, "_subscribe", side_effect=checked_update) as check:
            self.assertIn("result", self.call("events/subscribe"))
            check.assert_called_once()
        self.assertIsNotNone(self.app.bound())

    def test_same_second_confirmation_uses_transition_order_across_restart(self):
        marker = self.enroll()
        self.paused_run("before", updated_at=NOW)
        self.clock.now = NOW + 0.25
        self.app.confirm(marker)
        self.clock.now = NOW + 0.75
        self.paused_run("after", updated_at=NOW)
        self.app = self.make()
        self.app.tick()
        self.app.tick()
        self.assertEqual([event["run_id"] for event in self.sent], ["after"])

    def test_binding(self):
        self.assertIn('error',self.call('events/subscribe'))
        marker=self.enroll()
        self.paused_run('before',updated_at=NOW-1)
        self.app.tick()
        self.assertFalse(self.sent)
        with self.assertRaises(ValueError):self.app.confirm('other')
        self.app.confirm(marker)
        self.clock.now+=2
        self.paused_run('new',updated_at=NOW+2)
        self.app.tick()
        self.app=self.make()
        self.app.tick()
        self.assertEqual(len(self.sent),1)
        self.assertEqual(set(self.sent[0]),{'run_id','occurrence'})
        self.assertEqual(self.sent[0]['run_id'],'new')
        for args in [('muse','first'),('supervisor','other')]:
            with self.assertRaises(ValueError):self.make(*args)
        self.assertEqual(self.call('tools/list')['result']['tools'],[])
        self.assertIn('error',self.call('tools/call',{'name':'get_run'}))

    def test_revoke(self):
        self.app.confirm(self.enroll())
        bad=self.params|{'delivery':self.params['delivery']|{'url':'https://chatgpt.com/other'}}
        self.assertIn('error',self.call('events/subscribe',bad))
        self.assertIn('error',self.call('events/unsubscribe',bad))
        self.assertIsNotNone(self.app.bound())
        (self.rootdir/'enabled').unlink()
        self.assertFalse(self.app.live())
        self.call('events/unsubscribe')
        self.assertIsNone(self.app.bound())
        self.assertIn('error',self.call('events/subscribe'))

    def test_rotation_and_timeout(self):
        marker=self.enroll()
        self.clock.now+=301
        with self.assertRaises(ValueError):self.app.confirm(marker)
        self.app.probe()
        self.app.confirm(self.sent.pop()['run_id'])
        self.params['delivery']['secret']=self.new()
        self.assertIn('error',self.call('events/subscribe'))
        self.assertIsNone(self.app.bound())

    def test_separate_recipient_and_renewal(self):
        supervisor = self.app
        self.app.confirm(self.enroll())
        before = self.app.bound()
        self.assertIn('result', self.call('events/subscribe'))
        self.assertEqual(before, self.app.bound())
        self.rootdir = self.tmpdir/'muse'
        self.rootdir.mkdir(mode=0o700)
        self.app = self.make('muse','second')
        self.assertIsNone(self.app.bound())
        self.app.confirm(self.enroll())
        self.assertFalse(self.app.live())
        self.assertNotEqual(self.app.principal, supervisor.principal)
        self.assertIn('result', self.call('events/unsubscribe'))
        self.assertIsNone(self.app.bound())
        self.assertEqual(before, supervisor.bound())
        self.assertTrue(supervisor.live())

    def test_subscription_expiration(self):
        self.params['ttlMs']=1000
        self.app.confirm(self.enroll())
        self.clock.now+=1
        self.assertIsNone(self.app.bound())
        self.assertIn('error',self.call('events/subscribe'))

    def test_invalid_rotation_preserves_confirmed_pairing(self):
        self.app.confirm(self.enroll())
        original = self.app.bound()
        rotated = self.params | {"delivery": self.params["delivery"] | {"secret": self.new()}}
        for invalid in ({"ttlMs": 0}, {"cursor": "invalid"}, {"unknown": True}):
            self.assertIn("error", self.call("events/subscribe", rotated | invalid))
            self.assertEqual(self.app.bound(), original)
