from unittest.mock import patch

from experiment_dispatch import replay_once
from experiment_fixture import Rehearsal


class ExperimentDelivery(Rehearsal):
    def test_millisecond_subscription_and_renewal_keep_exact_deadline(self):
        self.subscribe(ttlMs=500)
        self.assertEqual(self.app.subscription["expires"], self.now + 0.5)
        self.assertEqual(replay_once(self.app), "idle")
        self.subscribe(ttlMs=1500)
        deadline = self.now + 1.5
        self.update()
        self.now += 0.25
        self.assertEqual(replay_once(self.app), "accepted")
        self.now = deadline
        self.assertEqual(replay_once(self.app), "inactive")
        self.assertIsNone(self.app.subscription)

    def test_410_after_incident_closes_still_retires_subscription(self):
        self.subscribe()
        self.update()

        def gone(*args):
            self.update(False)
            return 410, b""

        with patch.object(self.app, "peer", side_effect=gone):
            self.assertEqual(replay_once(self.app), "superseded")
        self.assertIsNone(self.app.subscription)
        self.update()
        self.assertEqual(replay_once(self.app), "inactive")

    def test_410_from_old_delivery_does_not_revoke_replacement(self):
        self.subscribe()
        self.update()
        original = self.app.generation
        peer = self.app.peer

        def replace(*args):
            self.app.close()
            self.app.peer = peer
            self.subscribe()
            return 410, b""

        self.app.peer = replace
        self.assertEqual(replay_once(self.app), "superseded")
        self.assertIsNotNone(self.app.subscription)
        self.assertNotEqual(self.app.generation, original)

    def test_ambiguous_acceptance_is_deduplicated_at_the_receiving_peer(self):
        self.subscribe()
        state = self.update()
        self.status = 0
        self.assertEqual(replay_once(self.app), "not_accepted")
        self.now += 9
        self.assertEqual(replay_once(self.app), "idle")
        self.status = 202
        self.now += 1
        self.assertEqual(replay_once(self.app), "accepted")
        self.assertEqual(replay_once(self.app), "idle")
        self.assertEqual(len(self.events), 1)
        self.assertEqual(len(self.calls), 3)  # one verification and two attempts
        old, new = self.calls[-2:]
        self.assertEqual(old[0], new[0])
        self.assertEqual(old[1]["webhook-id"], new[1]["webhook-id"])
        self.assertNotEqual(old[1]["webhook-signature"], new[1]["webhook-signature"])
        self.assertEqual(self.log.inspect(self.entry)["local"], state)
        self.assertEqual(self.queue.inspect(self.app.generation)[0]["status"], "accepted")

    def test_close_before_send_suppresses_old_occurrence(self):
        self.subscribe()
        self.update()
        current = self.queue.current

        def changed(*args):
            self.update(False)
            return current(*args)

        with patch.object(self.queue, "current", side_effect=changed):
            self.assertEqual(replay_once(self.app), "suppressed")
        self.assertEqual(self.events, {})
        self.assertEqual(replay_once(self.app), "idle")
        self.update()
        self.assertEqual(replay_once(self.app), "accepted")

    def test_permission_revocation_separate_from_subscription_expiry(self):
        self.subscribe()
        generation = self.app.generation
        self.update()
        self.status = 429
        self.assertEqual(replay_once(self.app), "not_accepted")
        self.permit = False
        self.assertEqual(replay_once(self.app), "inactive")
        self.assertIsNone(self.app.subscription)
        self.assertEqual(self.queue.inspect(generation)[0]["status"], "revoked")
        self.permit = True
        self.subscribe(ttlMs=10000)
        self.assertEqual(replay_once(self.app), "idle")
        self.now += 10
        self.assertEqual(replay_once(self.app), "inactive")
        self.assertIsNone(self.app.subscription)

    def test_410_revokes_and_unsupported_extension_disables_replay(self):
        self.subscribe()
        self.update()
        self.status = 410
        self.assertEqual(replay_once(self.app), "not_accepted")
        self.assertIsNone(self.app.subscription)
        self.subscribe()
        self.compatible = False
        self.assertEqual(replay_once(self.app), "inactive")
        self.assertIsNone(self.app.subscription)

    def test_approval_pm_and_workflow_have_no_implicit_experiment_rights(self):
        self.subscribe()
        self.update()
        for scope in ("pm", "workflow", "approval_recheck"):
            with self.assertRaises(PermissionError):
                self.app.request(scope, "events/list", {})
            with self.assertRaises(ValueError):
                self.subscribe(name="runner." + scope)
        self.assertEqual(len(self.calls), 1)
