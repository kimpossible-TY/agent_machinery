import base64
import json
import os
import secrets
from unittest.mock import patch
from test_observer import ObserverTestBase, NOW
from test_relay import MemoryVault
from paired_events import PairedEvents, NAME, FILTER, encode
import paired_service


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
        self.callback_status = 200
        self.vault=MemoryVault()
        self.rootdir=self.tmpdir/'supervisor'
        self.rootdir.mkdir(mode=0o700)
        self.app=self.make()
        self.params=dict(name=NAME,arguments=FILTER,delivery={'mode':'webhook',
            'url':'https://chatgpt.com/mock','secret':self.new()})

    def make(self,agent='supervisor',tunnel='first'):
        return PairedEvents(self.rootdir,agent,tunnel,self.reader(),self.vault,self.callback,self.clock.time)

    def new(self):
        return 'whsec_'+base64.b64encode(secrets.token_bytes(32)).decode()

    def callback(self,host,url,raw,headers):
        obj=json.loads(raw)
        if 'challenge' in obj:
            return 200,encode({'challenge':obj['challenge']})
        self.sent.append(obj['data'])
        return self.callback_status,b''

    def call(self,method,params=None):
        return self.app.rpc(dict(jsonrpc='2.0',method=method,id=1,params=params or self.params))

    def enroll(self):
        arm=self.rootdir/'enroll'
        arm.touch()
        os.utime(arm,(self.clock.now,self.clock.now))
        self.assertIn('result',self.call('events/subscribe'))
        self.app.probe()
        return self.sent.pop()['run_id']

    def enable(self):
        with (patch.object(paired_service, 'ROOT', self.rootdir),
              patch.object(paired_service, 'agent', return_value=(self.app, None)),
              patch.object(paired_service, 'report'),
              patch.object(paired_service.os, 'umask')):
            paired_service.main('enable')

    def test_refresh_holds_write_lock_from_authorization_through_update(self):
        import sqlite3
        from contextlib import closing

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
        self.enable()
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
        with self.assertRaises(ValueError):self.enable()
        with self.assertRaises(ValueError):self.app.confirm('other')
        self.app.confirm(marker)
        self.enable()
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
        self.enable()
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
        self.enable()
        self.params['delivery']['secret']=self.new()
        self.assertIn('error',self.call('events/subscribe'))
        self.assertFalse(self.app.live())
        self.assertIsNone(self.app.bound())
        self.app.confirm(self.enroll())
        self.paused_run('rotated', updated_at=int(self.clock.now))
        self.app.tick()
        self.assertEqual(self.sent, [])

    def test_separate_recipient_and_renewal(self):
        supervisor = self.app
        self.app.confirm(self.enroll())
        self.enable()
        before = self.app.bound()
        self.clock.now += 86399
        self.assertIn('result', self.call('events/subscribe'))
        self.assertEqual(before, self.app.bound())
        self.clock.now += 2
        self.paused_run('renewed', updated_at=int(self.clock.now))
        self.app = self.make()
        self.app.tick()
        self.assertEqual([event['run_id'] for event in self.sent], ['renewed'])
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
        self.enable()
        self.clock.now+=1
        self.assertIsNone(self.app.bound())
        self.assertFalse(self.app.live())
        self.assertIn('error',self.call('events/subscribe'))

    def test_invalid_rotation_preserves_confirmed_pairing(self):
        self.app.confirm(self.enroll())
        self.enable()
        original = self.app.bound()
        rotated = self.params | {"delivery": self.params["delivery"] | {"secret": self.new()}}
        for invalid in ({"ttlMs": 0}, {"cursor": "invalid"}, {"unknown": True}):
            self.assertIn("error", self.call("events/subscribe", rotated | invalid))
            self.assertEqual(self.app.bound(), original)
            self.assertTrue(self.app.live())

    def test_unsubscribe_and_repair_requires_enable_after_restart(self):
        self.app.confirm(self.enroll())
        self.enable()
        self.assertIn('result', self.call('events/unsubscribe'))
        enabled_after_unsubscribe = self.app.live()
        self.params['delivery']['secret'] = self.new()
        self.app.confirm(self.enroll())

        self.app = self.make()
        self.clock.now += 1
        self.paused_run('needs-enable', updated_at=int(self.clock.now))
        self.app.tick()
        self.assertEqual(self.sent, [])
        self.assertFalse(enabled_after_unsubscribe)
        self.enable()
        self.app.tick()
        self.assertEqual([event['run_id'] for event in self.sent], ['needs-enable'])

    def test_confirmation_clears_stale_enable_from_old_state(self):
        marker = self.enroll()
        # An older process could leave this file alongside an unconfirmed probe.
        (self.rootdir/'enabled').touch()
        self.app = self.make()
        with self.assertRaises(ValueError):
            self.app.confirm('wrong-marker')
        self.app.confirm(marker)
        self.paused_run('stale-enable', updated_at=NOW)
        self.app.tick()
        self.assertEqual(self.sent, [])
        self.enable()
        self.app.tick()
        self.assertEqual([event['run_id'] for event in self.sent], ['stale-enable'])

    def test_renewal_challenge_finishing_after_expiry_loses_consent(self):
        self.params['ttlMs'] = 301000
        self.app.confirm(self.enroll())
        self.enable()
        self.clock.now += 300

        def delayed(*args):
            self.clock.now += 2
            return self.callback(*args)

        self.app.send = delayed
        self.assertIn('error', self.call('events/subscribe'))
        self.app = self.make()
        self.assertFalse(self.app.live())
        self.assertIsNone(self.app.bound())
        self.paused_run('post-expiry', updated_at=int(self.clock.now))
        self.app.tick()
        self.assertEqual(self.sent, [])

    def test_expired_same_key_enrollment_requires_new_enable(self):
        self.params['ttlMs'] = 1000
        self.app.confirm(self.enroll())
        self.enable()
        self.clock.now += 1
        self.app.confirm(self.enroll())
        self.paused_run('expired', updated_at=int(self.clock.now))
        self.app.tick()
        self.assertEqual(self.sent, [])
        self.enable()
        self.app.tick()
        self.assertEqual([event['run_id'] for event in self.sent], ['expired'])

    def test_callback_removal_clears_enable_during_delivery(self):
        self.app.confirm(self.enroll())
        self.enable()
        self.paused_run('removed', updated_at=NOW)
        self.callback_status = 410
        self.app.tick()
        self.assertEqual([event['run_id'] for event in self.sent], ['removed'])
        self.assertFalse(self.app.live())
        self.assertIsNone(self.app.bound())
