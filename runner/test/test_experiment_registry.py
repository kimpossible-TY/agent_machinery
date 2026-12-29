import re
import tempfile
import unicodedata
import unittest
from collections import Counter
from pathlib import Path

from omb_runner.experiments import registry as registry_mod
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

    def test_policy_rejects_extra_keys_and_unused_digest_removed(self):
        self.assertFalse(hasattr(registry_mod, "digest"))
        cases = [
            ("notifications", "max_attemps", 4),
            ("review", "extra_field", True),
            ("review_control_only", "extra_field", 1),
            (None, "extra_field", False),
        ]
        for section, key, value in cases:
            policy = read_json(DATA / "policy.json")
            target = policy if section is None else policy[section]
            target[key] = value
            with self.subTest(section=section, key=key), self.assertRaises(ValueError):
                validate_policy(policy)

    def test_schema_parity_constraints(self):
        schema = read_json(DATA / "registry.schema.json")
        self.assertIn("(project, id, revision)", schema["properties"]["entries"]["description"])
        item_schema = schema["properties"]["entries"]["items"]
        source_re = re.compile(item_schema["properties"]["source"]["pattern"])
        for bad in (
            "../src", "a/../b", "a/..", "..", "/abs/path",
            "dashboard.py/", "a//b", "a/./b", "./a", "a/",
        ):
            self.assertIsNone(source_re.fullmatch(bad), msg=bad)
        for good in ("a..b/file.py", "runner/src/omb_runner/dashboard.py", "missing_ledger"):
            self.assertIsNotNone(source_re.fullmatch(good), msg=good)

        title_re = re.compile(item_schema["properties"]["title"]["pattern"])
        self.assertIsNone(title_re.fullmatch("tab\tinside"))
        self.assertIsNone(title_re.fullmatch(" line"))
        self.assertIsNotNone(title_re.fullmatch("정상 제목"))
        for key in ("baseline", "decision_role_proposed", "metric", "next_action", "owner_role_proposed",
                    "review", "rollback", "source", "stop_condition", "title", "unit", "version"):
            pattern = re.compile(item_schema["properties"][key]["pattern"])
            self.assertIsNone(pattern.fullmatch("internal\ttab"), msg=key)
            for bad in ("a\u061cb", "a\u0600b", "a\u180eb", "a\u205fb", "a\ufff9b", "a\ufffeb"):
                self.assertIsNone(pattern.fullmatch(bad), msg=(key, repr(bad)))
        entry_point_re = re.compile(item_schema["properties"]["entry_points"]["items"]["pattern"])
        self.assertIsNone(entry_point_re.fullmatch("internal\ttab"))
        for bad in ("a\u061cb", "a\u0600b", "a\u180eb", "a\u205fb", "a\ufff9b", "a\ufffeb"):
            self.assertIsNone(entry_point_re.fullmatch(bad), msg=repr(bad))
        self.assertEqual(item_schema["properties"]["title"]["pattern"], item_schema["properties"]["entry_points"]["items"]["pattern"])
        for cp in range(0x10000):
            if 0xD800 <= cp <= 0xDFFF:
                continue
            ch = chr(cp)
            if unicodedata.category(ch) == "Cn":
                continue
            for sample in (ch, f"a{ch}b"):
                self.assertEqual(
                    bool(title_re.fullmatch(sample)),
                    registry_mod.label(sample),
                    msg=(hex(cp), unicodedata.category(ch), repr(sample)),
                )

        obj = read_json(DATA / "registry.json")
        for row in obj["entries"]:
            self.assertIsNotNone(source_re.fullmatch(row["source"]), msg=row["source"])

        def matches_schema_rules(entry):
            if not source_re.fullmatch(entry["source"]):
                return False
            for key, spec in item_schema["properties"].items():
                if key not in entry or not isinstance(spec, dict):
                    continue
                if key == "entry_points":
                    pattern = re.compile(spec["items"]["pattern"])
                    if not all(pattern.fullmatch(item) for item in entry[key]):
                        return False
                elif "pattern" in spec and isinstance(entry[key], str):
                    if not re.fullmatch(spec["pattern"], entry[key]):
                        return False
            for rule in item_schema["allOf"]:
                cond = rule["if"]["properties"]
                matched = all(entry.get(k) == spec["const"] for k, spec in cond.items())
                branch = rule["then"] if matched else rule.get("else")
                if not branch:
                    continue
                for k, spec in branch["properties"].items():
                    if "const" in spec and entry.get(k) != spec["const"]:
                        return False
                    if "not" in spec and entry.get(k) == spec["not"]["const"]:
                        return False
            return True

        base = obj["entries"][0]
        invalid_cases = [
            {**base, "source": "../src"},
            {**base, "source": "runner/src/omb_runner/dashboard.py/"},
            {**base, "title": "tab\tinside"},
            {**base, "title": "a\u061cb"},
            {**base, "entry_points": ["ok", "a\u061cb"]},
            {**base, "entry_points": ["internal\ttab"]},
            {**base, "category": "warn", "track": "candidate", "origin": "external"},
            {**base, "category": "warn", "track": "unconfirmed", "origin": "main"},
            {**base, "category": "planned", "track": "candidate"},
            {**base, "category": "named", "track": "future"},
        ]
        for case in invalid_cases:
            with self.subTest(case=case):
                self.assertFalse(matches_schema_rules(case))
                with self.assertRaises(ValueError):
                    parse_registry({**obj, "entries": [case]})
        valid_cases = [
            base,
            {**base, "category": "warn", "track": "unconfirmed", "origin": "external"},
            {**base, "category": "planned", "track": "future"},
        ]
        for case in valid_cases:
            self.assertTrue(matches_schema_rules(case))
            parse_registry({**obj, "entries": [case]})
