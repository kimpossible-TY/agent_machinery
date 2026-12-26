import json

import dots_gateway as approvals
from experiment_events import NAME
from experiment_fixture import Rehearsal, secret


class ExperimentEvents(Rehearsal):
    def test_catalog_and_recipient_isolation(self):
        self.assertEqual(approvals.NAME, "runner.approval_recheck")
        self.assertEqual(approvals.FILTER, {"project": "lagrangian"})
        with self.assertRaises(ValueError):
            approvals.validate_subscription(self.params, False)
        for actor in ("unknown", "approval-dot", ""):
            with self.assertRaises(PermissionError):
                self.app.request(actor, "events/list", {})
        catalog = self.app.request(self.subject, "events/list", {})
        self.assertEqual([e["name"] for e in catalog["events"]], [NAME])
        for method in ("tools/call", "get_experiment", "approve", "resume", "merge"):
            with self.assertRaises(ValueError):
                self.app.request(self.subject, method, {})
        for parameters in (
            {"name": approvals.NAME},
            {"arguments": approvals.FILTER},
            {"arguments": {"project": "agent_machinery", "id": "finder-ranking"}},
            {"ttlMs": True},
            {"cursor": "old"},
            {"extra": True},
        ):
            with self.assertRaises(ValueError):
                self.subscribe(**parameters)
        self.assertFalse(self.calls)

    def test_invalid_challenge_target_signature_and_capability(self):
        for change in (
            {"url": "https://example.com/experiment"},
            {"url": "http://events.invalid/experiment"},
            {"mode": "email"},
            {"secret": "bad"},
            {"extra": "field"},
        ):
            with self.assertRaises(ValueError):
                self.subscribe(delivery={**self.params["delivery"], **change})
        self.assertEqual(self.calls, [])
        self.challenge_ok = False
        with self.assertRaises(OSError):
            self.subscribe()
        self.challenge_ok = True
        with self.assertRaises(OSError):
            self.subscribe(delivery={**self.params["delivery"], "secret": secret(3)})
        self.assertIsNone(self.app.subscription)
        self.compatible = False
        with self.assertRaises(PermissionError):
            self.subscribe()
        self.assertEqual(len(self.calls), 1)

    def test_renew_rotation_revoke_and_reenrollment(self):
        reply = self.subscribe(ttlMs=90000000)
        generation = self.app.generation
        self.assertEqual(self.app.subscription["expires"], self.now + 86400)
        self.assertIsNone(reply["cursor"])
        self.assertNotIn("whsec_", json.dumps(reply))
        self.now += 5
        self.assertEqual(self.subscribe()["id"], reply["id"])
        self.assertEqual(len(self.calls), 1)
        self.key = self.params["delivery"]["secret"] = secret(2)
        self.assertEqual(self.subscribe()["id"], reply["id"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.app.generation, generation)
        self.assertEqual(self.app.subscription["previous"], secret(1))
        for _ in range(2):
            self.assertEqual(self.app.request(self.subject, "events/unsubscribe", self.params), {})
        self.assertIsNone(self.app.subscription)
        self.assertNotEqual(self.subscribe()["id"], reply["id"])
        self.assertNotEqual(self.app.generation, generation)
        for item in self.log.directory.iterdir():
            self.assertNotIn(b"whsec_", item.read_bytes())
