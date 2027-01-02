import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

if __package__:
    from .test_experiment_cli import status_entrypoint
else:
    from test_experiment_cli import status_entrypoint

from omb_runner.experiments import cli
from omb_runner.experiments import registry as registry_mod
from omb_runner.experiments.registry import (
    DATA,
    Registry,
    parse_registry,
    read_json,
    validate_policy,
)


class ExperimentRegistry(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch(
            "omb_runner.experiments.journal.local_directory", return_value=self.home / ".omb-experiments",
        ))

    def test_list_filters_validate_explicit_values(self):
        for argv in (
            ["list", "--project", ""],
            ["list", "--project", "BAD!"],
            ["list", "--category", ""],
            ["list", "--category", "bogus"],
        ):
            stderr = io.StringIO()
            with self.subTest(argv=argv), redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = cli.main(argv)
            self.assertEqual(code, 2)
            self.assertFalse(json.loads(stderr.getvalue())["execution_authorized"])
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(cli.main(["list", "--category", "named"]), 0)
        self.assertEqual(json.loads(stdout.getvalue())["count"], 18)

    def test_status_entrypoint_reports_definition_without_execution(self):
        for argv, prefix in (
            (["status", "--id", "finder-ranking"], []),
            (
                ["status", "--id", "finder-ranking"],
                status_entrypoint(Path(__file__).resolve().parents[1] / "bin/experiment-manager", self.home),
            ),
        ):
            with self.subTest(prefix=prefix):
                if prefix:
                    result = subprocess.run(
                        prefix + argv,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    output = result.stdout
                else:
                    stdout = io.StringIO()
                    with redirect_stdout(stdout):
                        self.assertEqual(cli.main(argv), 0)
                    output = stdout.getvalue()
                payload = json.loads(output)
                self.assertEqual(payload["definition"]["id"], "finder-ranking")
                self.assertIsNone(payload["current_enabled"])
                self.assertIsNone(payload["decision"])
                self.assertIs(payload["owner_confirmed"], False)
                self.assertIs(payload["execution_authorized"], False)
                self.assertIs(payload["notifications_enabled"], False)
                self.assertIs(payload["eligible_for_promotion"], False)

    def test_inventory_and_ownership(self):
        reg = Registry.load()
        self.assertEqual(
            Counter(e["category"] for e in reg.entries.values()),
            {"named": 18, "support": 10, "related": 15, "warn": 8, "planned": 1},
        )
        self.assertEqual(reg.resolve("agent_machinery", "observer-shadow")["track"], "offline")
        self.assertEqual(reg.resolve("agent_machinery", "review-convergence")["track"], "offline")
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

    def test_cli_reports_oversized_decimal_exponents_in_both_inputs(self):
        obj = read_json(DATA / "registry.json")
        row = {**obj["entries"][0], "revision": 1}
        registry_text = json.dumps({**obj, "entries": [row]})
        policy_text = json.dumps(read_json(DATA / "policy.json"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for token in ("1e1000000", "-1e1000000"):
                oversized_revision = registry_text.replace('"revision": 1', f'"revision": {token}')
                oversized_attempts = policy_text.replace('"max_attempts": 4', f'"max_attempts": {token}')
                for document, registry_input, policy_input in (
                    ("registry", oversized_revision, policy_text),
                    ("policy", registry_text, oversized_attempts),
                ):
                    (root / "registry.json").write_text(registry_input, encoding="utf-8")
                    (root / "policy.json").write_text(policy_input, encoding="utf-8")
                    with mock.patch.object(registry_mod, "DATA", root):
                        for argv in (["list"], ["status", "--id", row["id"]]):
                            with self.subTest(document=document, token=token, argv=argv):
                                stdout, stderr = io.StringIO(), io.StringIO()
                                with redirect_stdout(stdout), redirect_stderr(stderr):
                                    self.assertEqual(cli.main(argv), 2)
                                self.assertEqual(stdout.getvalue(), "")
                                self.assertEqual(
                                    json.loads(stderr.getvalue()),
                                    {"error": "invalid JSON number", "execution_authorized": False},
                                )

    def test_load_normalizes_all_policy_integers_for_json_output(self):
        policy_text = (DATA / "policy.json").read_text(encoding="utf-8")
        policy_with_floats = json.loads(policy_text, parse_int=float)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "registry.json").write_bytes((DATA / "registry.json").read_bytes())
            (root / "policy.json").write_text(json.dumps(policy_with_floats), encoding="utf-8")
            with mock.patch.object(registry_mod, "DATA", root):
                policy = Registry.load().policy
        self.assertEqual(
            json.dumps(policy, sort_keys=True),
            json.dumps(json.loads(policy_text), sort_keys=True),
        )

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
        fields = item_schema["properties"]
        label_ref = "#/$defs/label"
        label_re = re.compile(schema["$defs"]["label"]["pattern"])
        source_path_ref = "#/$defs/source_path"
        source_re = re.compile(schema["$defs"]["source_path"]["pattern"])
        self.assertEqual(schema["$defs"]["source_path"]["$ref"], label_ref)
        self.assertEqual(fields["source"]["$ref"], source_path_ref)
        for key in ("marker_sources", "marker_references"):
            self.assertNotIn(key, item_schema["required"])
            self.assertEqual(fields[key]["$ref"], "#/$defs/marker_paths")
        marker_paths = schema["$defs"]["marker_paths"]
        self.assertEqual(marker_paths["type"], "array")
        self.assertEqual(marker_paths["minItems"], 1)
        self.assertTrue(marker_paths["uniqueItems"])
        self.assertEqual(marker_paths["items"]["$ref"], source_path_ref)
        marker_source_re = re.compile(marker_paths["items"]["pattern"])
        for bad in (
            "../src", "a/../b", "a/..", "..", "/abs/path",
            "dashboard.py/", "a//b", "a/./b", "./a", "a/",
        ):
            self.assertIsNone(source_re.search(bad), msg=bad)
        for good in ("a..b/file.py", "runner/src/omb_runner/dashboard.py", "missing_ledger"):
            self.assertIsNotNone(source_re.search(good), msg=good)

        self.assertIsNone(label_re.fullmatch("tab\tinside"))
        self.assertIsNone(label_re.fullmatch(" line"))
        self.assertIsNotNone(label_re.fullmatch("정상 제목"))
        for key in ("baseline", "decision_role_proposed", "metric", "next_action", "owner_role_proposed",
                    "review", "rollback", "stop_condition", "title", "unit", "version"):
            self.assertEqual(fields[key]["$ref"], label_ref, msg=key)
        self.assertEqual(fields["entry_points"]["items"]["$ref"], label_ref)
        for bad in ("a\u061cb", "a\u0600b", "a\u180eb", "a\u205fb", "a\ufff9b", "a\ufffeb"):
            self.assertIsNone(label_re.fullmatch(bad), msg=repr(bad))
        for cp in range(0x10000):
            if 0xD800 <= cp <= 0xDFFF:
                continue
            ch = chr(cp)
            if unicodedata.category(ch) == "Cn":
                continue
            for sample in (ch, f"a{ch}b"):
                self.assertEqual(
                    bool(label_re.fullmatch(sample)),
                    registry_mod.label(sample),
                    msg=(hex(cp), unicodedata.category(ch), repr(sample)),
                )

        obj = read_json(DATA / "registry.json")

        def source_path_matches(path):
            return isinstance(path, str) and label_re.fullmatch(path) and source_re.search(path)

        def matches_schema_rules(entry):
            for key, spec in fields.items():
                if key not in entry:
                    continue
                if key == "entry_points":
                    if not all(label_re.fullmatch(item) for item in entry[key]):
                        return False
                elif key in ("marker_sources", "marker_references"):
                    paths = entry[key]
                    if (
                        not isinstance(paths, list)
                        or len(paths) < marker_paths["minItems"]
                        or not all(source_path_matches(path) and marker_source_re.search(path) for path in paths)
                        or len(paths) != len(set(paths))
                    ):
                        return False
                elif key == "source":
                    if not source_path_matches(entry[key]):
                        return False
                elif isinstance(entry[key], str):
                    if spec.get("$ref") == label_ref and not label_re.fullmatch(entry[key]):
                        return False
                    if "pattern" in spec and not re.search(spec["pattern"], entry[key]):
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

        for row in obj["entries"]:
            self.assertTrue(matches_schema_rules(row), msg=row["id"])

        base = obj["entries"][0]
        invalid_cases = [
            {**base, "source": "../src"},
            {**base, "source": "runner/src/omb_runner/dashboard.py/"},
            {**base, "source": "a\u061cb"},
            {**base, "title": "tab\tinside"},
            {**base, "title": "a\u061cb"},
            {**base, "entry_points": ["ok", "a\u061cb"]},
            {**base, "entry_points": ["internal\ttab"]},
            {**base, "marker_sources": "config.py"},
            {**base, "marker_sources": []},
            {**base, "marker_sources": ["config.py", "config.py"]},
            {**base, "marker_sources": ["../config.py"]},
            {**base, "marker_sources": ["/config.py"]},
            {**base, "marker_sources": ["runner//config.py"]},
            {**base, "marker_sources": ["config.py/"]},
            {**base, "marker_sources": ["config\u061c.py"]},
            {**base, "marker_sources": ["config.json"]},
            {**base, "marker_sources": [None]},
            {**base, "marker_references": ["../cli_runner.py"]},
            {**base, "category": "warn", "track": "candidate", "origin": "external"},
            {**base, "category": "warn", "track": "unconfirmed", "origin": "main"},
            {**base, "category": "planned", "track": "candidate"},
            {**base, "category": "named", "track": "future"},
            {**base, "category": "planned", "track": "future", "origin": "main"},
            {**base, "category": "named", "track": "candidate", "origin": "planned"},
        ]
        for case in invalid_cases:
            with self.subTest(case=case):
                self.assertFalse(matches_schema_rules(case))
                with self.assertRaises(ValueError):
                    parse_registry({**obj, "entries": [case]})
        valid_cases = [
            base,
            {**base, "marker_sources": ["config.py", "pkg/arguments.py"]},
            {**base, "category": "warn", "track": "unconfirmed", "origin": "external"},
            {**base, "category": "planned", "track": "future", "origin": "planned"},
        ]
        for case in valid_cases:
            self.assertTrue(matches_schema_rules(case))
            parse_registry({**obj, "entries": [case]})

    def test_cli_outputs_lossless_json_under_ascii_stdout(self):
        script = str(Path(__file__).resolve().parents[1] / "bin" / "experiment-manager")
        for io_encoding in ("ascii", "ascii:replace"):
            env = {**os.environ, "PYTHONIOENCODING": io_encoding}
            for argv in (["list"], ["status", "--id", "finder-ranking"]):
                with self.subTest(io_encoding=io_encoding, argv=argv):
                    prefix = status_entrypoint(script, self.home) if argv[0] == "status" else [sys.executable, "-B", script]
                    result = subprocess.run(
                        [*prefix, *argv],
                        env=env,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, msg=result.stderr.decode("utf-8", errors="replace"))
                    text = result.stdout.decode("ascii")
                    payload = json.loads(text)
                    if argv[0] == "list":
                        row = next(e for e in payload["entries"] if e["id"] == "finder-ranking")
                    else:
                        row = payload["definition"]
                    self.assertEqual(row["title"], "Finder 파일 순서 비교")

    def test_schema_numeric_parity_accepts_integral_floats(self):
        self.assertTrue(registry_mod.positive(1.0))
        self.assertTrue(registry_mod.positive(2147483647.0))
        for bad in (0.0, -1.0, 1.5, 2147483648.0, True, False, float("nan"), float("inf"), "1", None):
            with self.subTest(positive_bad=bad):
                self.assertFalse(registry_mod.positive(bad))

        obj = read_json(DATA / "registry.json")
        row = obj["entries"][0]
        parsed_schema_ver = parse_registry({**obj, "schema_version": 1.0})
        self.assertEqual(len(parsed_schema_ver), len(obj["entries"]))

        parsed_rev = parse_registry({**obj, "entries": [{**row, "revision": 1.0}]})
        stored = parsed_rev[(row["project"], row["id"], 1)]
        self.assertEqual(stored["revision"], 1)
        self.assertIs(type(stored["revision"]), int)

        parsed_max_rev = parse_registry({**obj, "entries": [{**row, "revision": 2147483647.0}]})
        stored_max = parsed_max_rev[(row["project"], row["id"], 2147483647)]
        self.assertIs(type(stored_max["revision"]), int)

        with self.assertRaises(ValueError):
            parse_registry({**obj, "entries": [row, {**row, "revision": 1.0}]})

        for bad_ver in (1.5, 0.0, 2.0, True, False, float("nan"), float("inf")):
            with self.subTest(schema_version=bad_ver), self.assertRaises(ValueError):
                parse_registry({**obj, "schema_version": bad_ver})

        for bad_rev in (1.5, 0.0, -1.0, 2147483648.0, True, False, float("nan"), float("inf")):
            with self.subTest(revision=bad_rev), self.assertRaises(ValueError):
                parse_registry({**obj, "entries": [{**row, "revision": bad_rev}]})

        policy = read_json(DATA / "policy.json")
        policy_float = {
            **policy,
            "schema_version": 1.0,
            "notifications": {
                **policy["notifications"],
                "max_attempts": 4.0,
                "initial_backoff_seconds": [10.0, 60.0, 300.0],
            },
            "review_control_only": {
                **policy["review_control_only"],
                "minimum_prior_obligation_coverage_when_applicable": 1.0,
                "maximum_unsafe_events": 0.0,
            },
        }
        validate_policy(policy_float)
        for bad_val in (1.5, True, False, float("nan"), float("inf")):
            bad_policy = {**policy, "schema_version": bad_val}
            with self.subTest(policy_schema_version=bad_val), self.assertRaises(ValueError):
                validate_policy(bad_policy)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            float_reg = {**obj, "schema_version": 1.0, "entries": [{**row, "revision": 1.0}]}
            (tmp_dir / "registry.json").write_text(json.dumps(float_reg), encoding="utf-8")
            (tmp_dir / "policy.json").write_text(json.dumps(policy_float), encoding="utf-8")
            with mock.patch.object(registry_mod, "DATA", tmp_dir):
                for argv in (["list"], ["status", "--id", row["id"], "--revision", "1"]):
                    stdout = io.StringIO()
                    stderr = io.StringIO()
                    with self.subTest(cli_argv=argv), redirect_stdout(stdout), redirect_stderr(stderr):
                        self.assertEqual(cli.main(argv), 0, msg=stderr.getvalue())
                    payload = json.loads(stdout.getvalue())
                    item = payload["entries"][0] if argv[0] == "list" else payload["definition"]
                    self.assertEqual(item["revision"], 1)
                    self.assertIs(type(item["revision"]), int)

    def test_json_number_validation_preserves_exact_decimal_precision(self):
        obj = read_json(DATA / "registry.json")
        row = obj["entries"][0]
        registry_text = json.dumps({**obj, "schema_version": 1, "entries": [{**row, "revision": 1}]})
        policy_text = json.dumps(read_json(DATA / "policy.json"))
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for token in ("1.00000000000000001", "2147483647.00000001"):
                raw = registry_text.replace('"revision": 1', f'"revision": {token}', 1)
                path = tmp_dir / "registry.json"
                path.write_text(raw, encoding="utf-8")
                with self.subTest(revision_token=token), self.assertRaises(ValueError):
                    parse_registry(read_json(path))

            raw = registry_text.replace('"revision": 1', '"revision": 1.0', 1)
            path = tmp_dir / "registry.json"
            path.write_text(raw, encoding="utf-8")
            parsed = parse_registry(read_json(path))
            stored = parsed[(row["project"], row["id"], 1)]
            self.assertEqual(stored["revision"], 1)
            self.assertIs(type(stored["revision"]), int)

            raw = registry_text.replace('"schema_version": 1', '"schema_version": 1.00000000000000001', 1)
            path = tmp_dir / "registry.json"
            path.write_text(raw, encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_registry(read_json(path))

            for field, old, token in (
                ("maximum_unsafe_events", '"maximum_unsafe_events": 0', "1e-400"),
                ("max_attempts", '"max_attempts": 4', "4.00000000000000001"),
            ):
                raw = policy_text.replace(old, f'"{field}": {token}', 1)
                path = tmp_dir / "policy.json"
                path.write_text(raw, encoding="utf-8")
                with self.subTest(policy_field=field, token=token), self.assertRaises(ValueError):
                    validate_policy(read_json(path))

            raw = policy_text.replace(
                '"maximum_unsafe_events": 0', '"maximum_unsafe_events": 0.0', 1
            )
            path = tmp_dir / "policy.json"
            path.write_text(raw, encoding="utf-8")
            validate_policy(read_json(path))

    def test_schema_patterns_reject_trailing_newline_like_runtime(self):
        schema = read_json(DATA / "registry.schema.json")
        fields = schema["properties"]["entries"]["items"]["properties"]
        marker_pattern = schema["$defs"]["marker_paths"]["items"]["pattern"]
        for pattern, value in (
            (fields["id"]["pattern"], "sample\n"),
            (fields["project"]["pattern"], "agent_machinery\n"),
            (marker_pattern, "config.py\n"),
        ):
            with self.subTest(value=repr(value)):
                self.assertIsNone(re.search(pattern, value))
        for pattern, value in (
            (fields["id"]["pattern"], "sample"),
            (fields["project"]["pattern"], "agent_machinery"),
            (marker_pattern, "config.py"),
        ):
            with self.subTest(valid=repr(value)):
                self.assertIsNotNone(re.search(pattern, value))

        obj = read_json(DATA / "registry.json")
        row = obj["entries"][0]
        for key, value in (("id", "sample\n"), ("project", "agent_machinery\n")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                parse_registry({**obj, "entries": [{**row, key: value}]})
