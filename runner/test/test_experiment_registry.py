import tempfile
import unittest
from collections import Counter
from pathlib import Path

from omb_runner.experiments.registry import (
    DATA,
    Registry,
    parse_registry,
    read_json,
    validate_policy,
)


class ExperimentRegistry(unittest.TestCase):
    def test_inventory_and_ownership(self):
        reg = Registry.load()
        self.assertEqual(
            Counter(e["category"] for e in reg.entries.values()),
            {"named": 17, "support": 9, "related": 15, "warn": 8, "planned": 1},
        )
        self.assertEqual(reg.resolve("agent_machinery", "observer-shadow")["track"], "offline")
        self.assertEqual(reg.resolve("agent_machinery", "shadow-study")["version"], "shadow-study-1")
        self.assertEqual(reg.resolve("agent_machinery", "shadow-selective")["version"], "selective-v1")
        for key in ("shadow-plan", "shadow-domains", "shadow-review-egm", "ops-triage"):
            self.assertNotIn("version", reg.resolve("agent_machinery", key))
        self.assertEqual(len(reg.resolve("agent_machinery", "math-study")["entry_points"]), 57)
        self.assertEqual(reg.resolve("lagrangian", "warn-missing-ledger")["track"], "unconfirmed")
        with self.assertRaises(ValueError):
            reg.resolve("agent_machinery", "warn-missing-ledger")
        bad = read_json(DATA / "registry.json")
        bad["entries"].append(bad["entries"][0])
        with self.assertRaises(ValueError):
            parse_registry(bad)

    def test_require_complete_definition_and_separate_revisions(self):
        obj = read_json(DATA / "registry.json")
        row = obj["entries"][0]
        for key, value in [
            ("revision", True),
            ("source", "../src"),
            ("owner_role_proposed", ""),
            ("rollback", None),
            ("next_action", ""),
            ("enabled", True),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                parse_registry({**obj, "entries": [{**row, key: value}]})
        reg = Registry(parse_registry({**obj, "entries": [row, {**row, "revision": 2}]}), {})
        with self.assertRaises(ValueError):
            reg.resolve(row["project"], row["id"])
        self.assertEqual(reg.resolve(row["project"], row["id"], 2)["revision"], 2)

    def test_no_permissions_from_policy(self):
        for field in ("auto_promote", "auto_extend", "auto_rollback", "auto_ack", "execution_authorized"):
            policy = read_json(DATA / "policy.json")
            policy[field] = True
            with self.assertRaises(ValueError):
                validate_policy(policy)
        for key in ("enabled", "grant_decision_rights", "replay_pre_enrollment"):
            policy = read_json(DATA / "policy.json")
            policy["notifications"][key] = True
            with self.assertRaises(ValueError):
                validate_policy(policy)

    def test_reject_duplicate_fields_symlinks_and_non_finite_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "data"
            for raw in ('{"a":null,"a":true}', '{"value":1e999}', "[NaN]"):
                doc.write_text(raw)
                with self.assertRaises(ValueError):
                    read_json(doc)
            link = Path(tmp) / "link"
            link.symlink_to(doc)
            with self.assertRaises(OSError):
                read_json(link)
