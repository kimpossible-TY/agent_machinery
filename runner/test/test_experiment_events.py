import json
import unittest
from pathlib import Path

from omb_runner.experiments.events import CANDIDATE, EVENT, example, validate
from omb_runner.experiments.registry import DATA, REASONS, Registry, read_json


class EventShape(unittest.TestCase):
    def setUp(self):
        self.reg = Registry.load()
        self.body = read_json(Path(__file__).parent / "fixtures/experiments/events.json")

    def test_schema_and_five_reasons(self):
        definition = read_json(DATA / "dots-event.json")
        schema = read_json(DATA / "dots-envelope.schema.json")
        self.assertEqual(definition["payloadSchema"], schema["properties"]["data"])
        self.assertEqual(definition["name"], EVENT)
        self.assertEqual(set(definition["payloadSchema"]["properties"]["reason"]["enum"]), set(REASONS))
        self.assertEqual(validate(self.reg, self.body), self.body)
        for reason in REASONS:
            result = example(self.reg, reason, self.body["timestamp"])
            self.assertIs(result["simulation"], True)
            self.assertEqual(result["example"]["data"]["reason"], reason)
            self.assertLess(len(json.dumps(result["example"])), 4096)

    def test_both_event_schemas_limit_the_registered_candidate(self):
        payload = read_json(DATA / "dots-event.json")["payloadSchema"]
        envelope = read_json(DATA / "dots-envelope.schema.json")["properties"]["data"]
        for schema in (payload, envelope):
            for key, value in zip(("project", "experiment_id", "revision"), CANDIDATE, strict=True):
                with self.subTest(key=key):
                    self.assertIn(key, schema["required"])
                    self.assertEqual(schema["properties"][key].get("enum"), [value])
                    self.assertEqual(self.body["data"][key], value)

    def test_never_expand_the_scope_from_a_report(self):
        for key, value in [
            ("project", "lagrangian"),
            ("revision", True),
            ("revision", 2),
            ("experiment_id", "math-study"),
            ("experiment_id", "review-control"),
            ("occurrence", "exp_" + "a" * 32 + "\n"),
            ("reason", "approve"),
            ("url", "https://example.invalid"),
            ("command", "resume"),
            ("file", "path"),
            ("token", "test"),
            ("review", "text"),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(self.reg, {**self.body, "data": {**self.body["data"], key: value}})
        for key, value in [
            ("cursor", "old"),
            ("name", "runner.approval_recheck"),
            ("other", {}),
            ("timestamp", "2026-12-26"),
            ("eventId", "id"),
        ]:
            with self.assertRaises(ValueError):
                validate(self.reg, {**self.body, key: value})
        self.reg.entries[("agent_machinery", "finder-ranking", 2)] = {"revision": 2}
        with self.assertRaises(ValueError):
            validate(self.reg, self.body)
