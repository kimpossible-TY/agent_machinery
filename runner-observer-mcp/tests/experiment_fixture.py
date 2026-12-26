"""Only test code composes modules from both checkouts. The peer never opens a socket."""

import base64
import hmac
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from experiment_events import (
    DESTINATION,
    FILTER,
    HOST,
    NAME,
    ExperimentReplay,
    timestamp,
)

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "runner/src"), *sys.path]):
    from omb_runner.experiments.adapters import PROJECT_KEY
    from omb_runner.experiments.journal import Journal
    from omb_runner.experiments.outbox import ReplayOutbox
    from omb_runner.experiments.registry import DATA, Registry, read_json


def secret(byte):
    return "whsec_" + base64.b64encode(bytes([byte]) * 32).decode()


class Rehearsal(unittest.TestCase):
    def setUp(self):
        for target in ("socket.create_connection", "socket.getaddrinfo"):
            p = patch(target, side_effect=AssertionError("network"))
            p.start()
            self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        with patch("omb_runner.experiments.journal.local_directory", return_value=root / "private"):
            self.log = Journal()
        self.reg = Registry.load()
        self.entry = self.reg.resolve("agent_machinery", "finder-ranking")
        self.now = 1796102400
        self.subject = "fixture-dot"
        self.permit = True
        self.compatible = True
        self.queue = ReplayOutbox(self.reg, self.log)
        self.app = ExperimentReplay(
            owner=self.subject,
            allowed=lambda s, n, p: self.permit and (s, n, p) == (self.subject, NAME, FILTER["project"]),
            compatible=lambda: self.compatible,
            definition=read_json(DATA / "dots-event.json"),
            queue=self.queue,
            peer=self.peer,
            clock=lambda: self.now,
        )
        self.key = secret(1)
        self.challenge_ok = True
        self.status = 202
        self.calls, self.events = [], {}
        self.params = {
            "name": NAME,
            "arguments": dict(FILTER),
            "delivery": {"mode": "webhook", "url": DESTINATION, "secret": self.key},
        }
        self.report = {
            "schema_version": 1,
            "unlinked_deep_attempts": 0,
            "projection_failures": 0,
            "rounds": [
                {
                    "id": 1,
                    "previous_id": None,
                    "status": "complete",
                    "project_key": PROJECT_KEY,
                    "pr": 17,
                    "measurement_error": None,
                    "plan_status": "baseline",
                    "version": self.entry["version"],
                }
            ],
        }
        with patch("omb_runner.experiments.journal._now", return_value=timestamp(self.now)):
            states, _ = self.log.reconcile([self.entry], self.reg.policy)
            self.log.record(
                self.entry,
                self.reg.policy,
                expected_sequence=1,
                action="take",
                rationale="triage",
                expected_evidence=states[0]["observation"]["fingerprint"],
            )
            self.log.reconcile(
                [self.entry],
                self.reg.policy,
                report=self.report,
                start_calendar={
                    "project": "agent_machinery",
                    "zone": "UTC",
                    "through": "2027-12-31",
                    "holidays": [],
                },
            )

    def update(self, blocked=True):
        self.now += 1
        with patch("omb_runner.experiments.journal._now", return_value=timestamp(self.now)):
            states, _ = self.log.reconcile(
                [self.entry], self.reg.policy, missing=blocked, report=None if blocked else self.report
            )
        return states[0]

    def peer(self, host, url, raw, headers):
        self.assertEqual((host, url), (HOST, DESTINATION))
        message = (headers["webhook-id"] + "." + headers["webhook-timestamp"] + ".").encode() + raw
        mac = hmac.digest(base64.b64decode(self.key[6:]), message, "sha256")
        expected = "v1," + base64.b64encode(mac).decode()
        if not any(hmac.compare_digest(s, expected) for s in headers["webhook-signature"].split()):
            return 401, b""
        body = json.loads(raw)
        self.calls.append((raw, headers))
        if body.get("type") == "verification":
            echo = body["challenge"] if self.challenge_ok else "mismatch"
            return 200, json.dumps({"challenge": echo}).encode()
        self.assertEqual(headers["webhook-id"], body["eventId"])
        self.assertEqual(body["name"], NAME)
        self.events.setdefault(body["eventId"], body["data"])
        if self.status == 0:
            raise TimeoutError
        return self.status, b""

    def subscribe(self, **fields):
        return self.app.request(self.subject, "events/subscribe", {**self.params, **fields})
