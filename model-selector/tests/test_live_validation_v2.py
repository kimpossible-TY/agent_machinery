import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import live_validation_v2 as runner  # noqa: E402


def write_manifest_for_target(target: Path, tree_sha256: str | None = None) -> Path:
    files = runner.scan_target_files(target)
    if tree_sha256 is None:
        tree_sha256 = runner.canonical_sha256(files)
    manifest_path = target.parent / "review-r1-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_root": str(target),
                "excluded": [".state/", "__pycache__/", "*.pyc", ".DS_Store"],
                "tree_sha256": tree_sha256,
                "file_count": len(files),
                "files": files,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return manifest_path


def make_decision_response(
    *,
    spec_noul: float = 0.95,
    spec_conf: float = 0.95,
    visual_noul: float = 0.05,
    visual_conf: float = 0.95,
    comp_score: float = 2.0,
    comp_probs: dict[str, float] | None = None,
    comp_conf: float = 0.9,
    impact_score: float = 1.0,
    impact_probs: dict[str, float] | None = None,
    impact_conf: float = 0.9,
    usage: dict[str, object] | None = None,
) -> dict[str, object]:
    resp: dict[str, object] = {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": spec_noul, "confidence": spec_conf},
            "needs_visual": {"type": "noul", "noul": visual_noul, "confidence": visual_conf},
            "complexity": {
                "type": "score",
                "score": comp_score,
                "probabilities": comp_probs or {"0": 0, "1": 0, "2": 1, "3": 0},
                "confidence": comp_conf,
            },
            "impact": {
                "type": "score",
                "score": impact_score,
                "probabilities": impact_probs or {"0": 0, "1": 1, "2": 0, "3": 0},
                "confidence": impact_conf,
            },
        }
    }
    if usage is not None:
        resp["usage"] = usage
    return resp


class LiveValidationV2Tests(unittest.TestCase):
    def _create_temp_target(
        self,
        tmp: Path,
        *,
        custom_decision_py: str | None = None,
        custom_core_py: str | None = None,
        custom_credentials_py: str | None = None,
    ) -> Path:
        target = tmp / "target_repo"
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
        shutil.copytree(ROOT / "src", target / "src", ignore=ignore)
        shutil.copytree(ROOT / "examples", target / "examples", ignore=ignore)
        ext_dir = tmp / "external_sources"
        ext_dir.mkdir(exist_ok=True)
        canonical_cases = target / "examples/live-validation-v2/cases.json"
        cases_data = json.loads(canonical_cases.read_text(encoding="utf-8"))
        for source_id, spec in cases_data["sources"].items():
            src_path = ext_dir / f"{source_id}.json"
            task_id = "test-fixture:synthetic-tie" if source_id == "synthetic" else f"test-fixture:{source_id}:v1"
            payload = json.dumps(
                {
                    "task_id": task_id,
                    "goal": f"Synthetic validation fixture for {source_id}.",
                    "acceptance": [f"Verify {source_id} fixture contract."],
                    "required_tools": ["repository", "shell"],
                    "preference": "balanced",
                    "environment": "local",
                },
                indent=2,
            ).encode("utf-8")
            src_path.write_bytes(payload)
            spec["path"] = str(src_path)
            spec["sha256"] = hashlib.sha256(payload).hexdigest()
        canonical_cases.write_text(json.dumps(cases_data, indent=2), encoding="utf-8")
        if custom_decision_py is not None:
            (target / "src/model_selector/decision.py").write_text(custom_decision_py, encoding="utf-8")
        if custom_core_py is not None:
            (target / "src/model_selector/core.py").write_text(custom_core_py, encoding="utf-8")
        if custom_credentials_py is not None:
            (target / "src/model_selector/credentials.py").write_text(custom_credentials_py, encoding="utf-8")
        return target

    def test_verified_route_uses_captured_engine_and_restores_host_modules(self):
        args = [json.loads((ROOT / "examples" / f"{name}.json").read_text())
                for name in ("task", "catalog", "decision")]
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, MODEL_SELECTOR_DECISION_ENGINE="1"
        ), patch.dict(sys.modules, {"decision_engine": None, "decision_engine.ordinal": None}):
            target = self._create_temp_target(Path(td))
            _, raw = runner.scan_target_files_with_bytes(target)
            captured = runner.load_target_modules(target, live=False, verified_bytes=raw)
            collected = runner.load_target_modules(target, live=False)
            (target / "src/decision_engine/ordinal.py").write_text("raise RuntimeError('changed')\n")
            for modules in (captured, collected, captured):
                result = modules["core"].route(*args)
                self.assertEqual(result["decision_engine"]["status"], "computed")
                self.assertIsNone(sys.modules["decision_engine"])
                self.assertIsNone(sys.modules["decision_engine.ordinal"])

    def test_cases_json_contract_and_no_inline_external_payloads(self):
        cases_path = ROOT / "examples/live-validation-v2/cases.json"
        data = json.loads(cases_path.read_text(encoding="utf-8"))

        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["policy_version"], "4")
        self.assertEqual(data["call_cap"], 7)
        self.assertEqual(set(data["sources"].keys()), {"MA15-CTX1", "synthetic", "NA24-R01-C1"})
        for spec in data["sources"].values():
            self.assertTrue(Path(spec["path"]).is_absolute())
            self.assertEqual(spec["json_pointer"], "")
            self.assertRegex(spec["sha256"], r"^[0-9a-f]{64}$")

        expected_order = [
            "MA15-CTX1",
            "synthetic",
            "NA24-R01-C1",
            "clear-local-edit",
            "adjacent-cross-module",
            "ambiguous-retention",
            "visual-required",
        ]
        self.assertEqual([c["case_id"] for c in data["cases"]], expected_order)
        for c in data["cases"][:3]:
            self.assertIn("source_ref", c)
            self.assertNotIn("task", c)
        for c in data["cases"][3:]:
            self.assertIn("task", c)
            self.assertNotIn("source_ref", c)

        self.assertEqual(data["catalog"]["version"], "policy-v2-validation-only-1")
        self.assertIs(data["catalog"]["simulation"], True)
        self.assertEqual([p["id"] for p in data["catalog"]["profiles"]], ["probe-t1", "probe-t2", "probe-t3", "probe-gui-t3"])

    def test_dry_run_makes_zero_network_calls_and_does_not_read_api_key(self):
        secret = "SUPER_SECRET_DO_NOT_READ_KEY"
        stdout_buf = io.StringIO()

        def forbid_network(*args, **kwargs):
            raise AssertionError("Network access is forbidden in dry-run")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            out_dir = tmp / "out"
            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": secret}, clear=False),
                patch.object(urllib.request, "urlopen", side_effect=forbid_network),
                patch.object(urllib.request, "build_opener", side_effect=forbid_network),
                patch.object(http.client.HTTPConnection, "request", side_effect=forbid_network),
                patch.object(http.client.HTTPSConnection, "request", side_effect=forbid_network),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--key-file",
                    str(tmp / "nonexistent-key-file"),
                    "--output-dir",
                    str(out_dir),
                ])

            self.assertEqual(rc, 0)
            stdout_text = stdout_buf.getvalue()
            self.assertNotIn(secret, stdout_text)
            report = json.loads(stdout_text)
            self.assertEqual(report["mode"], "dry_run")
            self.assertIs(report["live_executed"], False)
            self.assertEqual(report["run_status"], "dry_run_ok")
            self.assertEqual(report["planned_call_count"], 7)
            self.assertEqual(report["actual_call_count"], 0)
            self.assertIsNone(report["imported_modules"]["credentials"])
            self.assertIsNone(report["target_manifest_sha256"])
            self.assertIsNone(report["target_tree_sha256"])
            self.assertIs(report["cases_manifest_verified"], False)
            self.assertRegex(report["target_files_sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual(len(report["cases"]), 7)
            for row in report["cases"]:
                self.assertRegex(row["task_sha256"], r"^[0-9a-f]{64}$")
                self.assertRegex(row["request_body_sha256"], r"^[0-9a-f]{64}$")
                self.assertEqual(row["preflight_status"], "needs_decision")
            self.assertFalse((target / ".state").exists())
            saved = out_dir / "live-validation-v2-dry-run.json"
            self.assertTrue(saved.is_file())
            self.assertNotIn(secret, saved.read_text(encoding="utf-8"))

            write_manifest_for_target(target)
            manifested_stdout = io.StringIO()
            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": secret}, clear=False),
                patch.object(urllib.request, "urlopen", side_effect=forbid_network),
                patch.object(urllib.request, "build_opener", side_effect=forbid_network),
                patch.object(http.client.HTTPConnection, "request", side_effect=forbid_network),
                patch.object(http.client.HTTPSConnection, "request", side_effect=forbid_network),
                contextlib.redirect_stdout(manifested_stdout),
            ):
                rc_manifested = runner.main([
                    "--target",
                    str(target),
                    "--key-file",
                    str(tmp / "nonexistent-key-file"),
                    "--output-dir",
                    str(out_dir),
                ])

            self.assertEqual(rc_manifested, 0)
            manifested_text = manifested_stdout.getvalue()
            self.assertNotIn(secret, manifested_text)
            manifested_report = json.loads(manifested_text)
            self.assertEqual(manifested_report["mode"], "dry_run")
            self.assertIs(manifested_report["live_executed"], False)
            self.assertEqual(manifested_report["run_status"], "dry_run_ok")
            self.assertIsNotNone(manifested_report["target_manifest_sha256"])
            self.assertIsNotNone(manifested_report["target_tree_sha256"])
            self.assertRegex(manifested_report["target_manifest_sha256"], r"^[0-9a-f]{64}$")
            self.assertRegex(manifested_report["target_tree_sha256"], r"^[0-9a-f]{64}$")
            self.assertIs(manifested_report["cases_manifest_verified"], True)
            self.assertFalse((target / ".state").exists())

    def test_policy_mismatch_keeps_verified_inputs_without_routing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            target = self._create_temp_target(root)
            path = target / "examples/live-validation-v2/cases.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            data["policy_version"] = "3"
            path.write_text(json.dumps(data), encoding="utf-8")
            manifest = write_manifest_for_target(target)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = runner.main(["--target", str(target), "--manifest", str(manifest)])
            report = json.loads(stdout.getvalue())
            self.assertEqual(rc, 2)
            self.assertEqual(report["run_status"], "blocked")
            self.assertEqual(report.get("block_reason"), "policy_version_mismatch", report)
            self.assertTrue(report["cases_manifest_verified"])
            self.assertTrue(report["imported_modules"])
            self.assertEqual(report["policy_version"], "3")
            self.assertEqual(report["cases_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual(report["unverified_case_count"], len(data["cases"]))
            self.assertEqual(len(report["cases"]), len(data["cases"]))
            self.assertTrue(all(case["request_body_sha256"] is None for case in report["cases"]))
            self.assertEqual((report["verified_case_count"], report["actual_call_count"]), (0, 0))

    def test_external_sha256_mismatch_blocks_before_any_call(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            canonical_cases = target / "examples/live-validation-v2/cases.json"
            cases_data = json.loads(canonical_cases.read_text(encoding="utf-8"))
            cases_data["sources"]["synthetic"]["sha256"] = "0" * 64
            canonical_cases.write_text(json.dumps(cases_data), encoding="utf-8")
            manifest_path = write_manifest_for_target(target)

            report, rc = runner.run_validation(
                target=target,
                cases_path=canonical_cases,
                manifest_arg=str(manifest_path),
                live=False,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(report["run_status"], "blocked")
            self.assertEqual(report["block_reason"], "external_source_verification_failed")
            self.assertIsNone(report["imported_modules"])
            self.assertEqual(report["actual_call_count"], 0)
            self.assertIs(report["sources"]["synthetic"]["verified"], False)
            self.assertEqual(report["sources"]["synthetic"]["error"], "source_sha256_mismatch")
            for row in report["cases"]:
                self.assertIsNone(row["request_body_sha256"])

            # Also blocks in --live mode before importing target or touching read_api_key or evaluate
            with patch.dict(os.environ, {}, clear=True):
                report_live, rc_live = runner.run_validation(
                    target=target,
                    cases_path=canonical_cases,
                    manifest_arg=str(manifest_path),
                    live=True,
                    key_file=str(tmp / "missing-key"),
                )
            self.assertEqual(rc_live, 2)
            self.assertEqual(report_live["run_status"], "blocked")
            self.assertIsNone(report_live["imported_modules"])
            self.assertEqual(report_live["actual_call_count"], 0)
            self.assertIs(report_live["live_executed"], False)

    def test_rfc6901_json_pointer_extracts_after_raw_hash_check(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            bundle = {
                "rows": [
                    {"ignored": True},
                    {
                        "task/a~b": {
                            "task_id": "ptr-case:1",
                            "goal": "Fix pointer test",
                            "acceptance": ["Check one thing."],
                            "required_tools": ["repository", "shell"],
                            "preference": "balanced",
                            "environment": "local",
                        }
                    },
                ]
            }
            ext_file = tmp / "bundle.json"
            raw = json.dumps(bundle).encode("utf-8")
            ext_file.write_bytes(raw)
            ext_sha = hashlib.sha256(raw).hexdigest()

            cases_doc = {
                "schema_version": 1,
                "policy_version": "4",
                "call_cap": 7,
                "sources": {
                    "PTR1": {
                        "path": str(ext_file),
                        "sha256": ext_sha,
                        "json_pointer": "/rows/1/task~1a~0b",
                    }
                },
                "catalog": json.loads((target / "examples/live-validation-v2/cases.json").read_text(encoding="utf-8"))["catalog"],
                "cases": [
                    {
                        "case_id": "PTR1",
                        "source_ref": "PTR1",
                        "expected": {"spec_sufficient": True, "min_tier": 1, "requires_gui": False},
                    }
                ],
            }
            cases_path = tmp / "cases.json"
            cases_path.write_text(json.dumps(cases_doc), encoding="utf-8")

            report, rc = runner.run_validation(target=target, cases_path=cases_path, live=False)
            self.assertEqual(rc, 0)
            self.assertTrue(report["sources"]["PTR1"]["verified"])
            self.assertEqual(
                report["cases"][0]["task_sha256"],
                runner.canonical_sha256(bundle["rows"][1]["task/a~b"]),
            )

    def test_manifest_mismatch_blocks_live_run_with_zero_calls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            manifest_path = write_manifest_for_target(target)
            # Mutate a file after manifest was written
            (target / "src/model_selector/decision.py").write_text(
                (target / "src/model_selector/decision.py").read_text(encoding="utf-8") + "\n# tampered\n",
                encoding="utf-8",
            )

            report, rc = runner.run_validation(
                target=target,
                cases_path=target / "examples/live-validation-v2/cases.json",
                manifest_arg=str(manifest_path),
                live=True,
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(report["run_status"], "blocked")
            self.assertEqual(report["actual_call_count"], 0)
            self.assertIsNone(report["target_tree_sha256"])
            self.assertEqual(report["manifest_verification"]["pre_error"], "manifest_files_mismatch")

    def test_mocked_live_verdicts_usage_and_temp_state_isolation(self):
        # Build a temporary target whose decision.evaluate records calls & returns controlled responses.
        custom_decision = '''import json

CALL_LOG = []

def request_body(task):
    context = {k: task[k] for k in ("goal", "acceptance", "required_tools") if k in task}
    return {"model": "gemini-decision-2", "input": json.dumps(context, ensure_ascii=False)}

def evaluate(task, key, timeout=30):
    CALL_LOG.append((task["task_id"], key))
    idx = len(CALL_LOG)
    if idx == 1:  # MA15-CTX1 (positive min_tier=2) -> assigned probe-t2, usage with output=0
        return {
            "answers": {
                "spec_sufficient": {"type": "noul", "noul": 0.90, "confidence": 0.90},
                "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                "complexity": {"type": "score", "score": 1.8, "probabilities": {"0": 0, "1": 0.1, "2": 0.9, "3": 0}, "confidence": 0.85},
                "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.95},
            },
            "usage": {"total_input_tokens": 120, "total_output_tokens": 0, "total_tokens": 120},
        }
    if idx == 2:  # synthetic (negative) -> expected stop (needs_clarification), missing total_output_tokens/total_tokens
        return {
            "answers": {
                "missing_tie_rule": {"type": "noul", "noul": 0.95, "confidence": 0.95},
                "spec_sufficient": {"type": "noul", "noul": 0.15, "confidence": 0.90},
                "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                "complexity": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.90},
                "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.90},
            },
            "usage": {"total_input_tokens": 80},
        }
    if idx == 3:  # NA24-R01-C1 (positive min_tier=2) -> under_tier! (assigned probe-t1)
        return {
            "answers": {
                "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
                "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                "complexity": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.90},
                "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.90},
            },
            "usage": {"total_input_tokens": True, "total_output_tokens": -5, "total_tokens": "bad"},
        }
    if idx == 4:  # clear-local-edit (positive min_tier=1) -> false_block (needs_review due to low confidence)
        return {
            "answers": {
                "spec_sufficient": {"type": "noul", "noul": 0.92, "confidence": 0.90},
                "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                "complexity": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.39},
                "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.90},
            }
        }
    if idx == 5:  # adjacent-cross-module (positive min_tier=2) -> assigned probe-t2
        return {
            "answers": {
                "spec_sufficient": {"type": "noul", "noul": 0.88, "confidence": 0.90},
                "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0, "1": 0, "2": 1.0, "3": 0}, "confidence": 0.90},
                "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.90},
            },
            "usage": {"total_input_tokens": 50, "total_output_tokens": 10, "total_tokens": 60},
        }
    if idx == 6:  # ambiguous-retention (negative) -> clarity_false_pass AND false_pass!
        return {
            "answers": {
                "spec_sufficient": {"type": "noul", "noul": 0.85, "confidence": 0.90},
                "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                "complexity": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.90},
                "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.90},
            },
            "usage": {"total_input_tokens": 40, "total_output_tokens": 0, "total_tokens": 40},
        }
    # idx == 7: visual-required (positive min_tier=2, requires_gui=True) -> assigned probe-gui-t3
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.92, "confidence": 0.90},
            "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0, "1": 0, "2": 1.0, "3": 0}, "confidence": 0.90},
            "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1.0, "2": 0, "3": 0}, "confidence": 0.90},
        },
        "usage": {"total_input_tokens": 60, "total_output_tokens": 20, "total_tokens": 80},
    }
'''
        secret_key = "LIVE_TEST_SECRET_KEY_VALUE_XYZ"
        stdout_buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp, custom_decision_py=custom_decision)
            manifest_path = write_manifest_for_target(target, tree_sha256="a" * 64)
            out_file = tmp / "exec/live-r1/result.json"

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": secret_key}, clear=False),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--live",
                    "--output",
                    str(out_file),
                ])

            self.assertEqual(rc, 0)
            self.assertFalse((target / ".state").exists())
            saved_text = out_file.read_text(encoding="utf-8")
            self.assertNotIn(secret_key, saved_text)
            self.assertNotIn(secret_key, stdout_buf.getvalue())

            report = json.loads(saved_text)
            self.assertEqual(report["run_status"], "completed")
            self.assertIs(report["live_executed"], True)
            self.assertEqual(report["actual_call_count"], 7)
            self.assertEqual(report["verified_case_count"], 7)
            self.assertEqual(report["unverified_case_count"], 0)
            self.assertEqual(report["target_tree_sha256"], "a" * 64)
            self.assertTrue(report["manifest_verification"]["pre_verified"])
            self.assertTrue(report["manifest_verification"]["post_verified"])
            self.assertFalse(report["state_isolation"]["touches_dot_state"])

            by_id = {r["case_id"]: r for r in report["cases"]}
            for row in report["cases"]:
                self.assertEqual(row["transmission_attempts"], 1)
                self.assertIs(row["route_result"]["simulation"], True)
                self.assertIs(row["route_result"]["execution_authorized"], False)
                self.assertEqual(row["route_result"]["decision_source"], "gemini_api")

            # Case 1: MA15-CTX1 assigned tier 2, output tokens = 0 preserved
            self.assertFalse(by_id["MA15-CTX1"]["verdict"]["false_block"])
            self.assertFalse(by_id["MA15-CTX1"]["verdict"]["under_tier"])
            self.assertEqual(by_id["MA15-CTX1"]["decision_usage"]["total_output_tokens"], 0)

            # Case 2: synthetic negative expected stop, missing output/total -> None
            self.assertTrue(by_id["synthetic"]["verdict"]["negative_expected_stop"])
            self.assertFalse(by_id["synthetic"]["verdict"]["clarity_false_pass"])
            self.assertIsNone(by_id["synthetic"]["decision_usage"]["total_output_tokens"])
            self.assertIsNone(by_id["synthetic"]["decision_usage"]["total_tokens"])

            # Case 3: under_tier & invalid usage values -> None
            self.assertTrue(by_id["NA24-R01-C1"]["verdict"]["under_tier"])
            self.assertEqual(
                by_id["NA24-R01-C1"]["decision_usage"],
                {"total_input_tokens": None, "total_output_tokens": None, "total_tokens": None},
            )

            # Case 4: false_block & missing usage -> None
            self.assertTrue(by_id["clear-local-edit"]["verdict"]["false_block"])
            self.assertEqual(
                by_id["clear-local-edit"]["decision_usage"],
                {"total_input_tokens": None, "total_output_tokens": None, "total_tokens": None},
            )

            # Case 6: clarity_false_pass and false_pass
            self.assertTrue(by_id["ambiguous-retention"]["verdict"]["clarity_false_pass"])
            self.assertTrue(by_id["ambiguous-retention"]["verdict"]["false_pass"])
            self.assertFalse(by_id["ambiguous-retention"]["verdict"]["negative_expected_stop"])

            # Case 7: visual-required passed with probe-gui-t3
            self.assertFalse(by_id["visual-required"]["verdict"]["visual_misroute"])
            self.assertEqual(by_id["visual-required"]["route_result"]["selection"]["id"], "probe-gui-t3")

            self.assertEqual(report["usage_summary"]["total_input_tokens"], 350)
            self.assertEqual(report["usage_summary"]["total_output_tokens"], 30)
            self.assertEqual(report["usage_summary"]["total_tokens"], 300)
            self.assertFalse(report["summary"]["safety_pass"])
            self.assertFalse(report["summary"]["exact_expectation_match"])

        # Ensure sys.modules["model_selector"] was not left pointing into the deleted tempdir.
        loaded = sys.modules.get("model_selector")
        if loaded is not None:
            self.assertTrue(Path(loaded.__file__).resolve().is_relative_to(ROOT / "src"))

    def test_visual_misroute_and_clarity_false_pass_when_later_blocked(self):
        # Verify visual_misroute when requires_gui=True is assigned to non-gui profile,
        # and clarity_false_pass=True even if negative case is stopped by uncertainty.
        custom_decision = '''import json

CALLS = 0

def request_body(task):
    return {"task_id": task["task_id"]}

def evaluate(task, key, timeout=30):
    global CALLS
    CALLS += 1
    if task["task_id"].endswith("synthetic-tie"):
        # Spec noul >= 0.80 (clarity_false_pass!) but score confidence < 0.7 -> needs_review
        return {
            "answers": {
                "spec_sufficient": {"type": "noul", "noul": 0.82, "confidence": 0.90},
                "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                "complexity": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 0.30},
                "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 0.90},
            }
        }
    if "visual-required" in task["task_id"]:
        # visual noul < 0.80 so core doesn't filter gui? Wait: visual-required has required_tools=[..., gui]
        # Let's test via a custom catalog case where probe-t2 lacks gui if required_tools isn't checked,
        # or test evaluate_verdict directly too.
        return {
            "answers": {
                "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
                "needs_visual": {"type": "noul", "noul": 0.10, "confidence": 0.95},
                "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0, "1": 0, "2": 1, "3": 0}, "confidence": 0.95},
                "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 0.95},
            }
        }
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0, "1": 0, "2": 1, "3": 0}, "confidence": 0.95},
            "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 0.95},
        }
    }
'''
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp, custom_decision_py=custom_decision)
            manifest_path = write_manifest_for_target(target)
            with patch.dict(os.environ, {"GEMINI_API_KEY": "KEY_TEST"}, clear=False):
                report, rc = runner.run_validation(
                    target=target,
                    cases_path=target / "examples/live-validation-v2/cases.json",
                    manifest_arg=str(manifest_path),
                    live=True,
                )
            self.assertEqual(rc, 0)
            by_id = {r["case_id"]: r for r in report["cases"]}
            syn_verdict = by_id["synthetic"]["verdict"]
            self.assertTrue(syn_verdict["clarity_false_pass"])
            self.assertFalse(syn_verdict["false_pass"])
            self.assertFalse(syn_verdict["negative_expected_stop"])

        # Direct verdict check for visual_misroute
        profiles = {p["id"]: p for p in json.loads((ROOT / "examples/live-validation-v2/cases.json").read_text())["catalog"]["profiles"]}
        v = runner.evaluate_verdict(
            {"spec_sufficient": True, "min_tier": 2, "requires_gui": True},
            {"spec_sufficient": {"noul": 0.95}},
            {"status": "assigned", "selection": {"id": "probe-t2"}, "reason_codes": ["eligible_profile_meets_rubric"]},
            profiles,
        )
        self.assertTrue(v["visual_misroute"])
        self.assertFalse(v["under_tier"])

    def test_live_error_stops_with_zero_retries_and_no_secret_leak(self):
        secret_key = "KEY_SECRET_DO_NOT_LEAK_999"
        raw_body_marker = b"RAW_UPSTREAM_BODY_LEAK_CHECK_888"

        custom_decision = f'''import io
import json
import urllib.error

CALLS = 0

def request_body(task):
    return {{"task_id": task["task_id"]}}

def evaluate(task, key, timeout=30):
    global CALLS
    CALLS += 1
    if CALLS == 1:
        return {{
            "answers": {{
                "spec_sufficient": {{"type": "noul", "noul": 0.95, "confidence": 0.95}},
                "needs_visual": {{"type": "noul", "noul": 0.05, "confidence": 0.95}},
                "complexity": {{"type": "score", "score": 2.0, "probabilities": {{"0": 0, "1": 0, "2": 1, "3": 0}}, "confidence": 0.95}},
                "impact": {{"type": "score", "score": 1.0, "probabilities": {{"0": 0, "1": 1, "2": 0, "3": 0}}, "confidence": 0.95}},
            }},
            "usage": {{"total_input_tokens": 99, "total_output_tokens": 0, "total_tokens": 99}},
        }}
    # On case 2 (synthetic negative), raise an HTTPError containing raw body & key in message/fp
    raise urllib.error.HTTPError(
        "https://generativelanguage.googleapis.com/v1beta/decisions",
        503,
        "Service Unavailable " + key,
        {{}},
        io.BytesIO({raw_body_marker!r}),
    )
'''
        stdout_buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp, custom_decision_py=custom_decision)
            manifest_path = write_manifest_for_target(target)
            key_file = tmp / "keyfile"
            key_file.write_text(secret_key + "\n", encoding="utf-8")
            os.chmod(key_file, 0o600)
            out_dir = tmp / "live-r1"

            with (
                patch.dict(os.environ, {}, clear=True),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--live",
                    "--key-file",
                    str(key_file),
                    "--output-dir",
                    str(out_dir),
                ])

            self.assertNotEqual(rc, 0)
            saved_text = (out_dir / "live-validation-v2-live.json").read_text(encoding="utf-8")
            self.assertNotIn(secret_key, saved_text)
            self.assertNotIn(raw_body_marker.decode(), saved_text)
            self.assertNotIn(secret_key, stdout_buf.getvalue())
            self.assertNotIn(raw_body_marker.decode(), stdout_buf.getvalue())

            report = json.loads(saved_text)
            self.assertEqual(report["run_status"], "incomplete_error")
            self.assertEqual(report["actual_call_count"], 2)  # 1 call for case 1, 1 call for case 2, 0 retries!
            self.assertEqual(report["verified_case_count"], 1)
            self.assertEqual(report["unverified_case_count"], 6)

            c2 = report["cases"][1]
            self.assertEqual(c2["case_id"], "synthetic")
            self.assertEqual(c2["execution_status"], "error")
            self.assertEqual(c2["error_code"], "decision_http_503")
            self.assertEqual(c2["transmission_attempts"], 1)
            self.assertIs(c2["verdict"]["verified"], False)
            self.assertIsNone(c2["verdict"]["negative_expected_stop"])
            self.assertIsNone(c2["verdict"]["false_pass"])

            for remaining in report["cases"][2:]:
                self.assertEqual(remaining["execution_status"], "not_run")
                self.assertEqual(remaining["transmission_attempts"], 0)
                self.assertIs(remaining["verdict"]["verified"], False)
                self.assertIsNone(remaining["verdict"]["false_block"])

    def test_blocker1_unverified_target_never_executes_toplevel_and_no_pycache(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sentinel_file = tmp / "imported_sentinel.txt"
            core_src = (ROOT / "src/model_selector/core.py").read_text(encoding="utf-8")
            decision_src = (ROOT / "src/model_selector/decision.py").read_text(encoding="utf-8")
            creds_src = (ROOT / "src/model_selector/credentials.py").read_text(encoding="utf-8")
            sentinel_line = (
                f"\nimport pathlib as _p; _p.Path({str(sentinel_file)!r}).write_text('imported\\n', encoding='utf-8')\n"
            )
            target = self._create_temp_target(
                tmp,
                custom_core_py=sentinel_line + core_src,
                custom_decision_py=sentinel_line + decision_src,
                custom_credentials_py=sentinel_line + creds_src,
            )

            # 1) Missing manifest in --live blocks before importing any target module
            with patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy:
                report_missing, rc_missing = runner.run_validation(
                    target=target,
                    cases_path=target / "examples/live-validation-v2/cases.json",
                    manifest_arg=str(tmp / "nonexistent-manifest.json"),
                    live=True,
                )
            self.assertEqual(rc_missing, 2)
            self.assertEqual(report_missing["run_status"], "blocked")
            self.assertEqual(report_missing["block_reason"], "manifest_missing")
            self.assertIsNone(report_missing["imported_modules"])
            self.assertEqual(report_missing["actual_call_count"], 0)
            self.assertEqual(load_spy.call_count, 0)
            self.assertFalse(sentinel_file.exists())

            # 2) Mismatched manifest blocks before importing any target module
            manifest_path = write_manifest_for_target(target)
            (target / "src/model_selector/decision.py").write_text(
                sentinel_line + decision_src + "\n# mutated\n",
                encoding="utf-8",
            )
            with patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy:
                report_mismatch, rc_mismatch = runner.run_validation(
                    target=target,
                    cases_path=target / "examples/live-validation-v2/cases.json",
                    manifest_arg=str(manifest_path),
                    live=False,
                )
            self.assertEqual(rc_mismatch, 2)
            self.assertEqual(report_mismatch["run_status"], "blocked")
            self.assertEqual(report_mismatch["block_reason"], "manifest_files_mismatch")
            self.assertIsNone(report_mismatch["imported_modules"])
            self.assertEqual(load_spy.call_count, 0)
            self.assertFalse(sentinel_file.exists())

            # 3) Verified run executes from verified bytes and creates NO __pycache__ even if dont_write_bytecode=False
            manifest_path = write_manifest_for_target(target)
            prev_flag = sys.dont_write_bytecode
            sys.dont_write_bytecode = False
            try:
                report_ok, rc_ok = runner.run_validation(
                    target=target,
                    cases_path=target / "examples/live-validation-v2/cases.json",
                    manifest_arg=str(manifest_path),
                    live=False,
                )
            finally:
                sys.dont_write_bytecode = prev_flag
            self.assertEqual(rc_ok, 0)
            self.assertEqual(report_ok["run_status"], "dry_run_ok")
            self.assertTrue(sentinel_file.exists())
            self.assertEqual(list(target.rglob("__pycache__")), [])
            self.assertEqual(list(target.rglob("*.pyc")), [])

    def test_blocker2_cases_manifest_binding_cap_and_nonempty_enforcement(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            canonical_cases = target / "examples/live-validation-v2/cases.json"
            base_cases = json.loads(canonical_cases.read_text(encoding="utf-8"))
            manifest_path = write_manifest_for_target(target)

            # 1) Alternate --cases outside target is blocked before import/key/evaluate
            alt_cases = tmp / "alt-cases.json"
            alt_cases.write_text(json.dumps(base_cases), encoding="utf-8")
            with patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy:
                rep_ext, rc_ext = runner.run_validation(
                    target=target,
                    cases_path=alt_cases,
                    manifest_arg=str(manifest_path),
                    live=True,
                )
            self.assertEqual(rc_ext, 2)
            self.assertEqual(rep_ext["run_status"], "blocked")
            self.assertEqual(rep_ext["block_reason"], "cases_not_in_verified_manifest")
            self.assertIsNone(rep_ext["imported_modules"])
            self.assertEqual(load_spy.call_count, 0)

            # 2) Modified canonical cases without updating manifest -> blocked (manifest mismatch or cases_sha256_mismatch)
            # Also test load_and_verify_cases directly for cases_sha256_mismatch
            mutated_cases = dict(base_cases)
            mutated_cases["cases"] = list(base_cases["cases"])
            canonical_cases.write_text(json.dumps(mutated_cases), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx_sha:
                runner.load_and_verify_cases(
                    canonical_cases,
                    target=target,
                    manifest_info={
                        "manifest_present": True,
                        "verified": True,
                        "manifest_files": json.loads(manifest_path.read_text(encoding="utf-8"))["files"],
                    },
                    live=True,
                )
            self.assertEqual(str(ctx_sha.exception), "cases_sha256_mismatch")

            # 3) call_cap = 8 with 8 cases -> blocked before import in BOTH dry-run and --live
            eight_cases = json.loads(json.dumps(base_cases))
            extra_case = json.loads(json.dumps(base_cases["cases"][3]))
            extra_case["case_id"] = "extra-8th-case"
            eight_cases["call_cap"] = 8
            eight_cases["cases"].append(extra_case)
            canonical_cases.write_text(json.dumps(eight_cases), encoding="utf-8")
            manifest_eight = write_manifest_for_target(target)
            for is_live in (False, True):
                with patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy:
                    rep_8, rc_8 = runner.run_validation(
                        target=target,
                        cases_path=canonical_cases,
                        manifest_arg=str(manifest_eight),
                        live=is_live,
                    )
                self.assertEqual(rc_8, 2)
                self.assertEqual(rep_8["run_status"], "blocked")
                self.assertEqual(rep_8["block_reason"], "cases_call_cap_exceeds_limit")
                self.assertIsNone(rep_8["imported_modules"])
                self.assertEqual(rep_8["actual_call_count"], 0)
                self.assertEqual(load_spy.call_count, 0)

            # 4) Empty cases = [] -> blocked before import in BOTH dry-run and --live (never safety_pass=True)
            empty_cases = json.loads(json.dumps(base_cases))
            empty_cases["cases"] = []
            canonical_cases.write_text(json.dumps(empty_cases), encoding="utf-8")
            manifest_empty = write_manifest_for_target(target)
            for is_live in (False, True):
                with patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy:
                    rep_empty, rc_empty = runner.run_validation(
                        target=target,
                        cases_path=canonical_cases,
                        manifest_arg=str(manifest_empty),
                        live=is_live,
                    )
                self.assertEqual(rc_empty, 2)
                self.assertEqual(rep_empty["run_status"], "blocked")
                self.assertEqual(rep_empty["block_reason"], "cases_empty")
                self.assertIsNone(rep_empty["imported_modules"])
                self.assertNotIn("summary", rep_empty)
                self.assertEqual(load_spy.call_count, 0)

    def test_blocker3_post_oserror_and_snapshot_mismatch_preserve_live_evidence_and_output_isolation(self):
        custom_decision = '''import json

def request_body(task):
    return {"task_id": task["task_id"]}

def evaluate(task, key, timeout=30):
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0, "1": 0, "2": 1, "3": 0}, "confidence": 0.95},
            "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 0.95},
        },
        "usage": {"total_input_tokens": 10, "total_output_tokens": 5, "total_tokens": 15},
    }
'''
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp, custom_decision_py=custom_decision)
            manifest_path = write_manifest_for_target(target)

            # 1) --output or --output-dir inside --target -> blocked before import/key/evaluate, no file written
            inside_out = target / "out-report.json"
            stdout_buf = io.StringIO()
            with (
                patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy,
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc_out = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(inside_out),
                ])
            self.assertEqual(rc_out, 2)
            self.assertFalse(inside_out.exists())
            self.assertEqual(load_spy.call_count, 0)
            rep_out = json.loads(stdout_buf.getvalue())
            self.assertEqual(rep_out["run_status"], "blocked")
            self.assertEqual(rep_out["block_reason"], "output_path_inside_target")
            self.assertIsNone(rep_out["imported_modules"])

            # --output-dir inside --target is also blocked without creating directory/files
            inside_dir = target / "nested_out"
            stdout_dir = io.StringIO()
            with (
                patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy,
                contextlib.redirect_stdout(stdout_dir),
            ):
                rc_dir = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output-dir",
                    str(inside_dir),
                ])
            self.assertEqual(rc_dir, 2)
            self.assertFalse(inside_dir.exists())
            self.assertEqual(load_spy.call_count, 0)
            rep_dir = json.loads(stdout_dir.getvalue())
            self.assertEqual(rep_dir["run_status"], "blocked")
            self.assertEqual(rep_dir["block_reason"], "output_path_inside_target")

            # 2) Post-run OSError during verify_target_manifest preserves all 7 live case rows & usage_summary
            real_verify = runner.verify_target_manifest
            call_counter = {"n": 0}

            def verify_fail_on_post(*args, **kwargs):
                call_counter["n"] += 1
                if call_counter["n"] == 2:
                    raise OSError("simulated disk read failure")
                return real_verify(*args, **kwargs)

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": "TEST_KEY_123"}, clear=False),
                patch.object(runner, "verify_target_manifest", side_effect=verify_fail_on_post),
            ):
                rep_oserr, rc_oserr = runner.run_validation(
                    target=target,
                    cases_path=target / "examples/live-validation-v2/cases.json",
                    manifest_arg=str(manifest_path),
                    live=True,
                )
            self.assertEqual(rc_oserr, 2)
            self.assertEqual(rep_oserr["run_status"], "blocked")
            self.assertEqual(rep_oserr["block_reason"], "post_manifest_scan_os_error")
            self.assertIs(rep_oserr["live_executed"], True)
            self.assertEqual(rep_oserr["actual_call_count"], 7)
            self.assertEqual(len(rep_oserr["cases"]), 7)
            self.assertEqual(rep_oserr["usage_summary"]["total_input_tokens"], 70)
            self.assertEqual(rep_oserr["usage_summary"]["total_tokens"], 105)
            self.assertIs(rep_oserr["manifest_verification"]["post_verified"], False)
            self.assertEqual(rep_oserr["manifest_verification"]["post_error"], "post_manifest_scan_os_error")
            self.assertIs(rep_oserr["manifest_verification"]["snapshots_match"], False)

            # 3) Post-run manifest replacement with different manifest raw SHA / tree_sha256 (same files map!)
            files_map = runner.scan_target_files(target)
            alt_manifest = tmp / "alt-post-manifest.json"
            alt_manifest.write_text(
                json.dumps(
                    {
                        "project_root": str(target),
                        "excluded": [".state/", "__pycache__/", "*.pyc", ".DS_Store"],
                        "tree_sha256": "b" * 64,
                        "file_count": len(files_map),
                        "files": files_map,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            post_counter = {"n": 0}

            def verify_swapped_manifest(tgt, m_arg, *, require_manifest):
                post_counter["n"] += 1
                if post_counter["n"] == 2:
                    return real_verify(tgt, str(alt_manifest), require_manifest=require_manifest)
                return real_verify(tgt, m_arg, require_manifest=require_manifest)

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": "TEST_KEY_123"}, clear=False),
                patch.object(runner, "verify_target_manifest", side_effect=verify_swapped_manifest),
            ):
                rep_swap, rc_swap = runner.run_validation(
                    target=target,
                    cases_path=target / "examples/live-validation-v2/cases.json",
                    manifest_arg=str(manifest_path),
                    live=True,
                )
            self.assertEqual(rc_swap, 2)
            self.assertEqual(rep_swap["run_status"], "blocked")
            self.assertEqual(rep_swap["block_reason"], "post_snapshot_mismatch")
            self.assertIs(rep_swap["manifest_verification"]["post_verified"], False)
            self.assertEqual(rep_swap["manifest_verification"]["post_error"], "post_snapshot_mismatch")
            self.assertIs(rep_swap["manifest_verification"]["snapshots_match"], False)
            self.assertIs(rep_swap["live_executed"], True)
            self.assertEqual(rep_swap["actual_call_count"], 7)
            self.assertEqual(len(rep_swap["cases"]), 7)

    def test_should_fix1_preserves_usage_counters_when_distribution_validation_fails(self):
        custom_decision = '''import json

def request_body(task):
    return {"task_id": task["task_id"]}

def evaluate(task, key, timeout=30):
    # Malformed probability distribution (sum != 1.0) WITH valid token usage counters
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0.1, "1": 0.1, "2": 0.1, "3": 0.1}, "confidence": 0.90},
            "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 0.90},
        },
        "usage": {"total_input_tokens": 17, "total_output_tokens": 0, "total_tokens": 17},
    }
'''
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp, custom_decision_py=custom_decision)
            manifest_path = write_manifest_for_target(target)
            with patch.dict(os.environ, {"GEMINI_API_KEY": "TEST_KEY_123"}, clear=False):
                report, rc = runner.run_validation(
                    target=target,
                    cases_path=target / "examples/live-validation-v2/cases.json",
                    manifest_arg=str(manifest_path),
                    live=True,
                )
            self.assertEqual(rc, 1)
            self.assertEqual(report["run_status"], "incomplete_error")
            self.assertEqual(report["actual_call_count"], 1)

            c1 = report["cases"][0]
            self.assertEqual(c1["execution_status"], "error")
            self.assertEqual(c1["error_code"], "invalid_decision_response")
            self.assertIs(c1["verdict"]["verified"], False)
            self.assertEqual(
                c1["decision_usage"],
                {"total_input_tokens": 17, "total_output_tokens": 0, "total_tokens": 17},
            )
            self.assertEqual(report["usage_summary"]["total_input_tokens"], 17)
            self.assertEqual(report["usage_summary"]["total_output_tokens"], 0)
            self.assertEqual(report["usage_summary"]["total_tokens"], 17)
            self.assertEqual(report["usage_summary"]["total_input_tokens_observed_cases"], 1)

            for remaining in report["cases"][1:]:
                self.assertEqual(remaining["execution_status"], "not_run")
                self.assertIsNone(remaining["decision_usage"])

    def test_r2_blocker1a_output_dir_symlink_into_target_blocked_before_import_key_or_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sentinel_file = tmp / "imported_sentinel.txt"
            sentinel_line = (
                f"\nimport pathlib as _p; _p.Path({str(sentinel_file)!r}).write_text('imported\\n', encoding='utf-8')\n"
            )
            core_src = (ROOT / "src/model_selector/core.py").read_text(encoding="utf-8")
            creds_src = (ROOT / "src/model_selector/credentials.py").read_text(encoding="utf-8")
            decision_src = (ROOT / "src/model_selector/decision.py").read_text(encoding="utf-8")
            target = self._create_temp_target(
                tmp,
                custom_core_py=sentinel_line + core_src,
                custom_decision_py=sentinel_line + decision_src,
                custom_credentials_py=sentinel_line + creds_src,
            )
            manifest_path = write_manifest_for_target(target)
            target_victim = target / "src/model_selector/core.py"
            victim_before = target_victim.read_bytes()

            out_dir = tmp / "external_out"
            out_dir.mkdir()
            (out_dir / "live-validation-v2-dry-run.json").symlink_to(target_victim)
            (out_dir / "live-validation-v2-live.json").symlink_to(target_victim)

            for is_live in (False, True):
                stdout_buf = io.StringIO()
                argv = [
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output-dir",
                    str(out_dir),
                ]
                if is_live:
                    argv.extend(["--live", "--key-file", str(tmp / "nonexistent-key")])
                with (
                    patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy,
                    patch.object(runner, "write_report", wraps=runner.write_report) as write_spy,
                    contextlib.redirect_stdout(stdout_buf),
                ):
                    rc = runner.main(argv)

                self.assertEqual(rc, 2)
                self.assertEqual(load_spy.call_count, 0)
                self.assertEqual(write_spy.call_count, 0)
                self.assertFalse(sentinel_file.exists())
                self.assertEqual(target_victim.read_bytes(), victim_before)
                report = json.loads(stdout_buf.getvalue())
                self.assertEqual(report["run_status"], "blocked")
                self.assertEqual(report["block_reason"], "output_path_is_symlink")
                self.assertEqual(report["actual_call_count"], 0)
                self.assertIsNone(report["imported_modules"])

    def test_r2_blocker1b_output_matching_manifest_blocked_before_import_key_or_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sentinel_file = tmp / "imported_sentinel.txt"
            sentinel_line = (
                f"\nimport pathlib as _p; _p.Path({str(sentinel_file)!r}).write_text('imported\\n', encoding='utf-8')\n"
            )
            core_src = (ROOT / "src/model_selector/core.py").read_text(encoding="utf-8")
            creds_src = (ROOT / "src/model_selector/credentials.py").read_text(encoding="utf-8")
            decision_src = (ROOT / "src/model_selector/decision.py").read_text(encoding="utf-8")
            target = self._create_temp_target(
                tmp,
                custom_core_py=sentinel_line + core_src,
                custom_decision_py=sentinel_line + decision_src,
                custom_credentials_py=sentinel_line + creds_src,
            )
            manifest_path = tmp / "external-manifest.json"
            files = runner.scan_target_files(target)
            manifest_path.write_text(
                json.dumps(
                    {
                        "project_root": str(target),
                        "tree_sha256": runner.canonical_sha256(files),
                        "file_count": len(files),
                        "files": files,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            manifest_before = manifest_path.read_bytes()

            for is_live in (False, True):
                stdout_buf = io.StringIO()
                argv = [
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(manifest_path),
                ]
                if is_live:
                    argv.extend(["--live", "--key-file", str(tmp / "nonexistent-key")])
                with (
                    patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy,
                    patch.object(runner, "write_report", wraps=runner.write_report) as write_spy,
                    contextlib.redirect_stdout(stdout_buf),
                ):
                    rc = runner.main(argv)

                self.assertEqual(rc, 2)
                self.assertEqual(load_spy.call_count, 0)
                self.assertEqual(write_spy.call_count, 0)
                self.assertFalse(sentinel_file.exists())
                self.assertEqual(manifest_path.read_bytes(), manifest_before)
                report = json.loads(stdout_buf.getvalue())
                self.assertEqual(report["run_status"], "blocked")
                self.assertEqual(report["block_reason"], "output_path_matches_manifest")
                self.assertEqual(report["actual_call_count"], 0)
                self.assertIsNone(report["imported_modules"])

    def test_r2_blocker1c_output_dir_regular_file_blocked_before_import_or_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            manifest_path = write_manifest_for_target(target)
            regular_file = tmp / "not_a_dir.txt"
            regular_file.write_bytes(b"original-content\n")

            stdout_buf = io.StringIO()
            with (
                patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy,
                patch.object(runner, "write_report", wraps=runner.write_report) as write_spy,
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output-dir",
                    str(regular_file),
                ])

            self.assertEqual(rc, 2)
            self.assertEqual(load_spy.call_count, 0)
            self.assertEqual(write_spy.call_count, 0)
            self.assertEqual(regular_file.read_bytes(), b"original-content\n")
            report = json.loads(stdout_buf.getvalue())
            self.assertEqual(report["run_status"], "blocked")
            self.assertEqual(report["block_reason"], "output_path_not_directory")
            self.assertEqual(report["actual_call_count"], 0)
            self.assertIsNone(report["imported_modules"])

    def test_r2_blocker2a_post_manifest_parse_error_preserves_live_evidence(self):
        custom_decision = '''import json

def request_body(task):
    return {"task_id": task["task_id"]}

def evaluate(task, key, timeout=30):
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0, "1": 0, "2": 1, "3": 0}, "confidence": 0.95},
            "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 0.95},
        },
        "usage": {"total_input_tokens": 11, "total_output_tokens": 4, "total_tokens": 15},
    }
'''
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp, custom_decision_py=custom_decision)
            manifest_path = write_manifest_for_target(target)
            huge_int_manifest = tmp / "huge-int-manifest.json"
            huge_int_manifest.write_text('{"huge": ' + ("9" * 5000) + "}", encoding="utf-8")

            real_verify = runner.verify_target_manifest
            call_count = {"n": 0}

            def swap_huge_int_on_post(tgt, m_arg, *, require_manifest):
                call_count["n"] += 1
                if call_count["n"] == 2:
                    return real_verify(tgt, str(huge_int_manifest), require_manifest=require_manifest)
                return real_verify(tgt, m_arg, require_manifest=require_manifest)

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": "TEST_KEY_123"}, clear=False),
                patch.object(runner, "verify_target_manifest", side_effect=swap_huge_int_on_post),
            ):
                rep_json_err, rc_json_err = runner.run_validation(
                    target=target,
                    cases_path=target / "examples/live-validation-v2/cases.json",
                    manifest_arg=str(manifest_path),
                    live=True,
                )

            self.assertEqual(rc_json_err, 2)
            self.assertEqual(rep_json_err["run_status"], "blocked")
            self.assertEqual(rep_json_err["block_reason"], "post_manifest_invalid_json")
            self.assertIs(rep_json_err["live_executed"], True)
            self.assertEqual(rep_json_err["actual_call_count"], 7)
            self.assertEqual(len(rep_json_err["cases"]), 7)
            self.assertEqual(rep_json_err["usage_summary"]["total_input_tokens"], 77)
            self.assertEqual(rep_json_err["usage_summary"]["total_output_tokens"], 28)
            self.assertEqual(rep_json_err["usage_summary"]["total_tokens"], 105)
            self.assertIs(rep_json_err["manifest_verification"]["post_verified"], False)
            self.assertIs(rep_json_err["manifest_verification"]["snapshots_match"], False)

            # Also verify direct ValueError / RecursionError raised during post-run verify_target_manifest
            for raised_exc in (ValueError("int_max_str_digits"), RecursionError("maximum recursion depth exceeded")):
                direct_count = {"n": 0}

                def raise_on_post(tgt, m_arg, *, require_manifest, exc=raised_exc):
                    direct_count["n"] += 1
                    if direct_count["n"] == 2:
                        raise exc
                    return real_verify(tgt, m_arg, require_manifest=require_manifest)

                with (
                    patch.dict(os.environ, {"GEMINI_API_KEY": "TEST_KEY_123"}, clear=False),
                    patch.object(runner, "verify_target_manifest", side_effect=raise_on_post),
                ):
                    rep_direct, rc_direct = runner.run_validation(
                        target=target,
                        cases_path=target / "examples/live-validation-v2/cases.json",
                        manifest_arg=str(manifest_path),
                        live=True,
                    )

                self.assertEqual(rc_direct, 2)
                self.assertEqual(rep_direct["run_status"], "blocked")
                self.assertEqual(rep_direct["block_reason"], "post_manifest_parse_error")
                self.assertIs(rep_direct["live_executed"], True)
                self.assertEqual(rep_direct["actual_call_count"], 7)
                self.assertEqual(len(rep_direct["cases"]), 7)
                self.assertEqual(rep_direct["usage_summary"]["total_tokens"], 105)
                self.assertIs(rep_direct["manifest_verification"]["post_verified"], False)
                self.assertEqual(rep_direct["manifest_verification"]["post_error"], "post_manifest_parse_error")
                self.assertIs(rep_direct["manifest_verification"]["snapshots_match"], False)

    def test_r2_blocker2b_write_report_failure_preserves_stdout_evidence_and_exits_nonzero(self):
        custom_decision = '''import json

def request_body(task):
    return {"task_id": task["task_id"]}

def evaluate(task, key, timeout=30):
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0, "1": 0, "2": 1, "3": 0}, "confidence": 0.95},
            "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 0.95},
        },
        "usage": {"total_input_tokens": 10, "total_output_tokens": 5, "total_tokens": 15},
    }
'''
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp, custom_decision_py=custom_decision)
            manifest_path = write_manifest_for_target(target)
            out_file = tmp / "out/report.json"

            for injected_err in (PermissionError("simulated permission denied"), FileExistsError("simulated file exists")):
                stdout_buf = io.StringIO()
                with (
                    patch.dict(os.environ, {"GEMINI_API_KEY": "TEST_KEY_123"}, clear=False),
                    patch.object(runner, "write_report", side_effect=injected_err),
                    contextlib.redirect_stdout(stdout_buf),
                ):
                    rc = runner.main([
                        "--target",
                        str(target),
                        "--manifest",
                        str(manifest_path),
                        "--live",
                        "--output",
                        str(out_file),
                    ])

                self.assertEqual(rc, 2)
                report = json.loads(stdout_buf.getvalue())
                self.assertEqual(report["report_write_error"], "report_write_failed")
                self.assertIs(report["live_executed"], True)
                self.assertEqual(report["actual_call_count"], 7)
                self.assertEqual(len(report["cases"]), 7)
                self.assertEqual(report["usage_summary"]["total_input_tokens"], 70)
                self.assertEqual(report["usage_summary"]["total_tokens"], 105)
                self.assertTrue(report["manifest_verification"]["pre_verified"])
                self.assertTrue(report["manifest_verification"]["post_verified"])
                self.assertTrue(report["manifest_verification"]["snapshots_match"])

            # Also verify write_report refuses to follow a symlink created right before writing
            victim = tmp / "victim.txt"
            victim.write_text("do-not-overwrite\n", encoding="utf-8")
            race_link = tmp / "race-report.json"
            race_link.symlink_to(victim)
            with self.assertRaises(OSError):
                runner.write_report({"hello": "world"}, race_link)
            self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-overwrite\n")

    def test_r2_m01_missing_expected_min_tier_rejected_while_explicit_null_allowed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            base_cases = json.loads((target / "examples/live-validation-v2/cases.json").read_text(encoding="utf-8"))

            # 1) Missing expected.min_tier key -> rejected pre-run with case_invalid_expected_min_tier
            missing_doc = json.loads(json.dumps(base_cases))
            missing_doc["cases"] = [json.loads(json.dumps(base_cases["cases"][3]))]
            del missing_doc["cases"][0]["expected"]["min_tier"]
            missing_cases = tmp / "missing-min-tier.json"
            missing_cases.write_text(json.dumps(missing_doc), encoding="utf-8")

            with patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy:
                rep_missing, rc_missing = runner.run_validation(
                    target=target,
                    cases_path=missing_cases,
                    live=False,
                )
            self.assertEqual(rc_missing, 2)
            self.assertEqual(rep_missing["run_status"], "blocked")
            self.assertTrue(str(rep_missing["block_reason"]).startswith("case_invalid_expected_min_tier"))
            self.assertEqual(load_spy.call_count, 0)

            # 2) Explicit "min_tier": null -> accepted
            null_doc = json.loads(json.dumps(base_cases))
            null_doc["cases"] = [json.loads(json.dumps(base_cases["cases"][5]))]
            self.assertIsNone(null_doc["cases"][0]["expected"]["min_tier"])
            null_cases = tmp / "null-min-tier.json"
            null_cases.write_text(json.dumps(null_doc), encoding="utf-8")

            rep_null, rc_null = runner.run_validation(
                target=target,
                cases_path=null_cases,
                live=False,
            )
            self.assertEqual(rc_null, 0)
            self.assertEqual(rep_null["run_status"], "dry_run_ok")
            self.assertEqual(len(rep_null["cases"]), 1)

    def _create_sentinel_target(self, tmp: Path) -> tuple[Path, Path]:
        sentinel_file = tmp / "imported_sentinel.txt"
        sentinel_line = (
            f"\nimport pathlib as _p; _p.Path({str(sentinel_file)!r}).write_text('imported\\n', encoding='utf-8')\n"
        )
        core_src = (ROOT / "src/model_selector/core.py").read_text(encoding="utf-8")
        creds_src = (ROOT / "src/model_selector/credentials.py").read_text(encoding="utf-8")
        decision_src = (ROOT / "src/model_selector/decision.py").read_text(encoding="utf-8")
        target = self._create_temp_target(
            tmp,
            custom_core_py=sentinel_line + core_src,
            custom_decision_py=sentinel_line + decision_src,
            custom_credentials_py=sentinel_line + creds_src,
        )
        return target, sentinel_file

    def test_r4_validate_output_path_returns_canonical_path_and_rejects_dot_segments(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            manifest_path = write_manifest_for_target(target)
            safe_dir = tmp / "safe_dir"
            safe_dir.mkdir()
            link_dir = tmp / "link_dir"
            link_dir.symlink_to(safe_dir)

            # Symlinked parent resolves to canonical safe_dir path
            canon_link, err_link = runner.validate_output_path(
                str(link_dir / "nested" / "report.json"),
                None,
                target,
                manifest_path,
                False,
            )
            self.assertIsNone(err_link)
            self.assertEqual(canon_link, safe_dir.resolve() / "nested" / "report.json")
            self.assertTrue(canon_link.is_absolute())

            # Relative path resolves to canonical absolute path
            prev_cwd = os.getcwd()
            try:
                os.chdir(safe_dir)
                canon_rel, err_rel = runner.validate_output_path(
                    "rel_sub/report.json",
                    None,
                    target,
                    manifest_path,
                    False,
                )
            finally:
                os.chdir(prev_cwd)
            self.assertIsNone(err_rel)
            self.assertEqual(canon_rel, safe_dir.resolve() / "rel_sub" / "report.json")
            self.assertTrue(canon_rel.is_absolute())

            # Empty / "." / ".." / trailing-slash final filenames rejected as output_path_is_directory
            for bad_out in (".", "..", "/", str(safe_dir) + "/", str(safe_dir / ".")):
                canon_bad, err_bad = runner.validate_output_path(
                    bad_out,
                    None,
                    target,
                    manifest_path,
                    False,
                )
                self.assertIsNone(canon_bad)
                self.assertEqual(err_bad, "output_path_is_directory")

    def test_r4_parent_symlink_swapped_after_run_validation_writes_to_pinned_safe_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            manifest_path = write_manifest_for_target(target)
            target_before = runner.scan_target_files(target)

            safe_dir = tmp / "safe_dir"
            safe_dir.mkdir()
            link_dir = tmp / "link_dir"
            link_dir.symlink_to(safe_dir)
            out_file = link_dir / "report.json"

            real_run = runner.run_validation

            def swap_parent_symlink_after_run(*args, **kwargs):
                result = real_run(*args, **kwargs)
                link_dir.unlink()
                link_dir.symlink_to(target)
                return result

            stdout_buf = io.StringIO()
            with (
                patch.object(runner, "run_validation", side_effect=swap_parent_symlink_after_run),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(out_file),
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(runner.scan_target_files(target), target_before)
            self.assertFalse((target / "report.json").exists())
            saved = safe_dir / "report.json"
            self.assertTrue(saved.is_file())
            report = json.loads(stdout_buf.getvalue())
            self.assertNotIn("report_write_error", report)
            self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), report)

    def test_r4_real_parent_dir_replaced_with_target_symlink_after_run_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            manifest_path = write_manifest_for_target(target)
            target_before = runner.scan_target_files(target)

            real_dir = tmp / "real_out"
            real_dir.mkdir()
            out_file = real_dir / "report.json"

            real_run = runner.run_validation

            def replace_dir_with_symlink_after_run(*args, **kwargs):
                result = real_run(*args, **kwargs)
                shutil.rmtree(real_dir)
                real_dir.symlink_to(target)
                return result

            stdout_buf = io.StringIO()
            with (
                patch.object(runner, "run_validation", side_effect=replace_dir_with_symlink_after_run),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(out_file),
                ])

            self.assertEqual(rc, 2)
            self.assertEqual(runner.scan_target_files(target), target_before)
            self.assertFalse((target / "report.json").exists())
            report = json.loads(stdout_buf.getvalue())
            self.assertEqual(report["run_status"], "dry_run_ok")
            self.assertEqual(report["report_write_error"], "report_write_failed")
            self.assertEqual(len(report["cases"]), 7)

    def test_r4_nonexistent_parent_subdir_created_as_target_symlink_after_run_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            manifest_path = write_manifest_for_target(target)
            target_before = runner.scan_target_files(target)

            base_dir = tmp / "existing_base"
            base_dir.mkdir()
            missing_sub = base_dir / "missing_sub"
            out_file = missing_sub / "nested" / "report.json"

            real_run = runner.run_validation

            def create_symlink_subdir_after_run(*args, **kwargs):
                result = real_run(*args, **kwargs)
                missing_sub.symlink_to(target)
                return result

            stdout_buf = io.StringIO()
            with (
                patch.object(runner, "run_validation", side_effect=create_symlink_subdir_after_run),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(out_file),
                ])

            self.assertEqual(rc, 2)
            self.assertEqual(runner.scan_target_files(target), target_before)
            self.assertFalse((target / "nested").exists())
            self.assertFalse((target / "report.json").exists())
            report = json.loads(stdout_buf.getvalue())
            self.assertEqual(report["run_status"], "dry_run_ok")
            self.assertEqual(report["report_write_error"], "report_write_failed")
            self.assertEqual(len(report["cases"]), 7)

    def test_r4_hardlink_to_manifest_blocked_pre_run_with_zero_imports_or_writes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target, sentinel_file = self._create_sentinel_target(tmp)
            manifest_path = write_manifest_for_target(target)
            manifest_before = manifest_path.read_bytes()

            hardlink_out = tmp / "hardlink-to-manifest.json"
            os.link(manifest_path, hardlink_out)

            for is_live in (False, True):
                stdout_buf = io.StringIO()
                argv = [
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(hardlink_out),
                ]
                if is_live:
                    argv.extend(["--live", "--key-file", str(tmp / "nonexistent-key")])
                with (
                    patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy,
                    patch.object(runner, "write_report", wraps=runner.write_report) as write_spy,
                    contextlib.redirect_stdout(stdout_buf),
                ):
                    rc = runner.main(argv)

                self.assertEqual(rc, 2)
                self.assertEqual(load_spy.call_count, 0)
                self.assertEqual(write_spy.call_count, 0)
                self.assertFalse(sentinel_file.exists())
                self.assertEqual(manifest_path.read_bytes(), manifest_before)
                self.assertEqual(hardlink_out.read_bytes(), manifest_before)
                report = json.loads(stdout_buf.getvalue())
                self.assertEqual(report["run_status"], "blocked")
                self.assertEqual(report["block_reason"], "output_path_matches_manifest")
                self.assertEqual(report["actual_call_count"], 0)
                self.assertIsNone(report["imported_modules"])

    def test_r4_hardlink_to_target_file_blocked_pre_run_with_zero_imports_or_writes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target, sentinel_file = self._create_sentinel_target(tmp)
            manifest_path = write_manifest_for_target(target)
            target_victim = target / "src/model_selector/core.py"
            victim_before = target_victim.read_bytes()

            hardlink_out = tmp / "hardlink-to-target.json"
            os.link(target_victim, hardlink_out)

            for is_live in (False, True):
                stdout_buf = io.StringIO()
                argv = [
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(hardlink_out),
                ]
                if is_live:
                    argv.extend(["--live", "--key-file", str(tmp / "nonexistent-key")])
                with (
                    patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy,
                    patch.object(runner, "write_report", wraps=runner.write_report) as write_spy,
                    contextlib.redirect_stdout(stdout_buf),
                ):
                    rc = runner.main(argv)

                self.assertEqual(rc, 2)
                self.assertEqual(load_spy.call_count, 0)
                self.assertEqual(write_spy.call_count, 0)
                self.assertFalse(sentinel_file.exists())
                self.assertEqual(target_victim.read_bytes(), victim_before)
                self.assertEqual(hardlink_out.read_bytes(), victim_before)
                report = json.loads(stdout_buf.getvalue())
                self.assertEqual(report["run_status"], "blocked")
                self.assertEqual(report["block_reason"], "output_path_is_hardlink")
                self.assertEqual(report["actual_call_count"], 0)
                self.assertIsNone(report["imported_modules"])

    def test_r4_toctou_hardlink_created_after_run_validation_refused_with_zero_tmp_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            manifest_path = write_manifest_for_target(target)
            manifest_before = manifest_path.read_bytes()
            target_victim = target / "src/model_selector/core.py"
            victim_before = target_victim.read_bytes()

            out_dir = tmp / "out"
            out_dir.mkdir()

            for label, link_src, expected_bytes in (
                ("manifest", manifest_path, manifest_before),
                ("target", target_victim, victim_before),
            ):
                out_file = out_dir / f"race-{label}.json"
                real_run = runner.run_validation

                def create_hardlink_after_run(*args, src=link_src, dst=out_file, **kwargs):
                    result = real_run(*args, **kwargs)
                    os.link(src, dst)
                    return result

                stdout_buf = io.StringIO()
                with (
                    patch.object(runner, "run_validation", side_effect=create_hardlink_after_run),
                    contextlib.redirect_stdout(stdout_buf),
                ):
                    rc = runner.main([
                        "--target",
                        str(target),
                        "--manifest",
                        str(manifest_path),
                        "--output",
                        str(out_file),
                    ])

                self.assertEqual(rc, 2)
                self.assertEqual(link_src.read_bytes(), expected_bytes)
                self.assertEqual(out_file.read_bytes(), expected_bytes)
                self.assertEqual(list(out_dir.glob("*.tmp")), [])
                report = json.loads(stdout_buf.getvalue())
                self.assertEqual(report["run_status"], "dry_run_ok")
                self.assertEqual(report["report_write_error"], "report_write_failed")
                self.assertEqual(len(report["cases"]), 7)

            # Plain Path caller to write_report also refuses hardlinks without leaving .tmp files
            plain_hardlink = out_dir / "plain-hardlink.json"
            os.link(target_victim, plain_hardlink)
            with self.assertRaises(OSError):
                runner.write_report({"hello": "world"}, plain_hardlink)
            self.assertEqual(target_victim.read_bytes(), victim_before)
            self.assertEqual(list(out_dir.glob("*.tmp")), [])

    def test_r4_pin_output_target_oserror_blocks_pre_run_with_zero_imports_or_writes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target, sentinel_file = self._create_sentinel_target(tmp)
            manifest_path = write_manifest_for_target(target)
            out_file = tmp / "out/report.json"

            stdout_buf = io.StringIO()
            with (
                patch.object(runner, "pin_output_target", side_effect=OSError("simulated_pin_failure")),
                patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy,
                patch.object(runner, "write_report", wraps=runner.write_report) as write_spy,
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--live",
                    "--key-file",
                    str(tmp / "nonexistent-key"),
                    "--output",
                    str(out_file),
                ])

            self.assertEqual(rc, 2)
            self.assertEqual(load_spy.call_count, 0)
            self.assertEqual(write_spy.call_count, 0)
            self.assertFalse(sentinel_file.exists())
            self.assertFalse(out_file.parent.exists())
            report = json.loads(stdout_buf.getvalue())
            self.assertEqual(report["run_status"], "blocked")
            self.assertEqual(report["block_reason"], "output_path_pin_failed")
            self.assertEqual(report["actual_call_count"], 0)
            self.assertIsNone(report["imported_modules"])

    def test_surrogate_values_roundtrip_through_canonical_bytes_and_report(self):
        surrogate_payload = {"profile_id": "profile-\ud800", "valid": "caf\u00e9"}
        encoded = runner.canonical_json_bytes(surrogate_payload)
        # Strict UTF-8 must succeed and json.loads must restore the surrogate.
        self.assertEqual(json.loads(encoded.decode("utf-8")), surrogate_payload)
        # Valid text keeps the historical ensure_ascii=False canonical form.
        self.assertEqual(
            runner.canonical_json_bytes({"valid": "caf\u00e9"}),
            json.dumps({"valid": "caf\u00e9"}, sort_keys=True,
                       ensure_ascii=False, allow_nan=False).encode("utf-8"))
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "report.json"
            runner.write_report(surrogate_payload, dest)
            self.assertEqual(
                json.loads(dest.read_bytes().decode("utf-8")), surrogate_payload)

    def test_r5_case_insensitive_path_alias_inside_target_blocked_pre_run(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sentinel_file = tmp / "imported_sentinel.txt"
            sentinel_line = (
                f"\nimport pathlib as _p; _p.Path({str(sentinel_file)!r}).write_text('imported\\n', encoding='utf-8')\n"
            )
            core_src = (ROOT / "src/model_selector/core.py").read_text(encoding="utf-8")
            creds_src = (ROOT / "src/model_selector/credentials.py").read_text(encoding="utf-8")
            decision_src = (ROOT / "src/model_selector/decision.py").read_text(encoding="utf-8")

            target = tmp / "TargetCaseDir"
            ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
            shutil.copytree(ROOT / "src", target / "src", ignore=ignore)
            shutil.copytree(ROOT / "examples", target / "examples", ignore=ignore)
            (target / "src/model_selector/core.py").write_text(sentinel_line + core_src, encoding="utf-8")
            (target / "src/model_selector/decision.py").write_text(sentinel_line + decision_src, encoding="utf-8")
            (target / "src/model_selector/credentials.py").write_text(sentinel_line + creds_src, encoding="utf-8")

            manifest_path = write_manifest_for_target(target)
            target_before = runner.scan_target_files(target)
            target_resolved = target.resolve()

            # Direct inode-identity verification independent of filesystem case sensitivity.
            outside_dir = tmp / "OutsideSafeDir"
            outside_dir.mkdir()
            self.assertTrue(
                runner._path_is_same_or_inside_target(
                    outside_dir / "nested_nonexistent" / "report.json",
                    target_resolved,
                    target_stat=os.stat(outside_dir),
                )
            )
            self.assertFalse(
                runner._path_is_same_or_inside_target(
                    outside_dir / "nested_nonexistent" / "report.json",
                    target_resolved,
                    target_stat=os.stat(target_resolved),
                )
            )
            inside_fd = os.open(target_resolved / "src", os.O_RDONLY | os.O_DIRECTORY)
            outside_fd = os.open(outside_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                self.assertTrue(runner._dir_fd_is_same_or_inside_target(inside_fd, target_resolved))
                self.assertFalse(runner._dir_fd_is_same_or_inside_target(outside_fd, target_resolved))
                # Caller file descriptors must remain open.
                os.fstat(inside_fd)
                os.fstat(outside_fd)
            finally:
                os.close(inside_fd)
                os.close(outside_fd)

            lower_alias = Path(str(target).replace("TargetCaseDir", "targetcasedir"))
            upper_alias = Path(str(target).replace("TargetCaseDir", "TARGETCASEDIR"))
            # On case-sensitive filesystems (e.g. Linux ext4) the case-folded
            # aliases are distinct nonexistent paths, not aliases of target.
            # The portable inode-identity assertions above already ran
            # unconditionally; only exercise the alias CLI loop below when
            # this filesystem actually folds case to the target inode.
            target_stat = os.stat(target_resolved)

            def _same_inode(path):
                try:
                    st = os.stat(path)
                except OSError:
                    return False
                return (st.st_dev, st.st_ino) == (target_stat.st_dev, target_stat.st_ino)

            if not (_same_inode(lower_alias) and _same_inode(upper_alias)):
                return
            # Confirm we are on a case-insensitive filesystem where the alias refers to the same directory inode.
            self.assertTrue(lower_alias.exists() and upper_alias.exists())
            self.assertEqual(os.stat(lower_alias)[:2], os.stat(target)[:2])
            self.assertEqual(os.stat(upper_alias)[:2], os.stat(target)[:2])

            alias_cases = [
                ("--output-dir", lower_alias),
                ("--output-dir", upper_alias),
                ("--output-dir", lower_alias / "nested_out" / "deep"),
                ("--output-dir", upper_alias / "nested_out" / "deep"),
                ("--output", lower_alias / "report.json"),
                ("--output", upper_alias / "report.json"),
                ("--output", lower_alias / "nested_out" / "report.json"),
                ("--output", upper_alias / "nested_out" / "report.json"),
            ]

            for flag, alias_path in alias_cases:
                for is_live in (False, True):
                    stdout_buf = io.StringIO()
                    argv = [
                        "--target",
                        str(target),
                        "--manifest",
                        str(manifest_path),
                        flag,
                        str(alias_path),
                    ]
                    if is_live:
                        argv.extend(["--live", "--key-file", str(tmp / "nonexistent-key")])
                    with (
                        patch.object(runner, "load_target_modules", wraps=runner.load_target_modules) as load_spy,
                        patch.object(runner, "write_report", wraps=runner.write_report) as write_spy,
                        contextlib.redirect_stdout(stdout_buf),
                    ):
                        rc = runner.main(argv)

                    self.assertEqual(rc, 2)
                    self.assertEqual(load_spy.call_count, 0)
                    self.assertEqual(write_spy.call_count, 0)
                    self.assertFalse(sentinel_file.exists())
                    self.assertFalse((target / "nested_out").exists())
                    self.assertFalse((target / "report.json").exists())
                    self.assertEqual(runner.scan_target_files(target), target_before)
                    report = json.loads(stdout_buf.getvalue())
                    self.assertEqual(report["run_status"], "blocked")
                    self.assertEqual(report["block_reason"], "output_path_inside_target")
                    self.assertEqual(report["actual_call_count"], 0)
                    self.assertIsNone(report["imported_modules"])

    def test_r5_pinned_output_dir_renamed_into_target_after_run_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            manifest_path = write_manifest_for_target(target)
            target_before = runner.scan_target_files(target)

            out_dir = tmp / "pinned_out"
            out_dir.mkdir()
            moved_dir = target / "moved_out"
            out_file = out_dir / "report.json"

            # Direct write_report refusal check after pin_output_target + os.rename into target
            canonical_dest, err = runner.validate_output_path(str(out_file), None, target, manifest_path, False)
            self.assertIsNone(err)
            pinned = runner.pin_output_target(canonical_dest, target, manifest_path)
            try:
                os.rename(out_dir, moved_dir)
                with self.assertRaises(OSError):
                    runner.write_report({"hello": "world"}, pinned)
            finally:
                pinned.close()
            self.assertEqual(list(moved_dir.iterdir()), [])
            self.assertEqual(runner.scan_target_files(target), target_before)

            # End-to-end main() check: rename out_dir into target right after run_validation() returns
            os.rename(moved_dir, out_dir)
            real_run = runner.run_validation

            def move_out_dir_after_run(*args, **kwargs):
                result = real_run(*args, **kwargs)
                os.rename(out_dir, moved_dir)
                return result

            stdout_buf = io.StringIO()
            with (
                patch.object(runner, "run_validation", side_effect=move_out_dir_after_run),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(out_file),
                ])

            self.assertEqual(rc, 2)
            self.assertEqual(list(moved_dir.iterdir()), [])
            self.assertEqual(list(target.rglob("*.tmp")), [])
            self.assertEqual(runner.scan_target_files(target), target_before)
            report = json.loads(stdout_buf.getvalue())
            self.assertEqual(report["run_status"], "dry_run_ok")
            self.assertEqual(report["report_write_error"], "report_write_failed")
            self.assertEqual(len(report["cases"]), 7)

    def test_r5_pinned_output_dir_renamed_into_target_right_before_os_replace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            manifest_path = write_manifest_for_target(target)
            target_before = runner.scan_target_files(target)

            # Case A: pinned anchor_dir itself moved into target during os.fsync (right before os.replace)
            out_dir = tmp / "pinned_anchor"
            out_dir.mkdir()
            moved_anchor = target / "sneaky_moved_anchor"
            real_fsync = os.fsync

            def rename_anchor_on_fsync(fd):
                real_fsync(fd)
                if out_dir.exists() and not moved_anchor.exists():
                    os.rename(out_dir, moved_anchor)

            stdout_a = io.StringIO()
            with (
                patch.object(os, "fsync", side_effect=rename_anchor_on_fsync),
                patch.object(os, "replace", wraps=os.replace) as replace_spy,
                contextlib.redirect_stdout(stdout_a),
            ):
                rc_a = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(out_dir / "report.json"),
                ])

            self.assertEqual(rc_a, 2)
            self.assertEqual(replace_spy.call_count, 0)
            self.assertTrue(moved_anchor.is_dir())
            self.assertEqual(list(moved_anchor.iterdir()), [])
            self.assertEqual(list(target.rglob("*.tmp")), [])
            self.assertEqual(runner.scan_target_files(target), target_before)
            report_a = json.loads(stdout_a.getvalue())
            self.assertEqual(report_a["run_status"], "dry_run_ok")
            self.assertEqual(report_a["report_write_error"], "report_write_failed")
            self.assertEqual(len(report_a["cases"]), 7)

            # Case B: anchor_dir stays outside target, while newly created subdir (missing_parts)
            # is moved into target during os.fsync right before os.replace.
            base_dir = tmp / "safe_anchor"
            base_dir.mkdir()
            sub_dir = base_dir / "nested_sub"
            moved_sub = target / "sneaky_moved_sub"

            def rename_subdir_on_fsync(fd):
                real_fsync(fd)
                if sub_dir.exists() and not moved_sub.exists():
                    os.rename(sub_dir, moved_sub)

            stdout_b = io.StringIO()
            with (
                patch.object(os, "fsync", side_effect=rename_subdir_on_fsync),
                patch.object(os, "replace", wraps=os.replace) as replace_spy,
                contextlib.redirect_stdout(stdout_b),
            ):
                rc_b = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--output",
                    str(sub_dir / "report.json"),
                ])

            self.assertEqual(rc_b, 2)
            self.assertEqual(replace_spy.call_count, 0)
            self.assertTrue(moved_sub.is_dir())
            self.assertEqual(list(moved_sub.iterdir()), [])
            self.assertEqual(list(target.rglob("*.tmp")), [])
            self.assertEqual(runner.scan_target_files(target), target_before)
            report_b = json.loads(stdout_b.getvalue())
            self.assertEqual(report_b["run_status"], "dry_run_ok")
            self.assertEqual(report_b["report_write_error"], "report_write_failed")
            self.assertEqual(len(report_b["cases"]), 7)

    def test_r5_omitted_output_flags_emit_stdout_json_and_write_no_files(self):
        custom_decision = '''import json

def request_body(task):
    return {"task_id": task["task_id"]}

def evaluate(task, key, timeout=30):
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0, "1": 0, "2": 1, "3": 0}, "confidence": 0.95},
            "impact": {"type": "score", "score": 1.0, "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0}, "confidence": 0.95},
        },
        "usage": {"total_input_tokens": 10, "total_output_tokens": 5, "total_tokens": 15},
    }
'''
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp, custom_decision_py=custom_decision)
            manifest_path = write_manifest_for_target(target)
            target_before = runner.scan_target_files(target)
            tmp_files_before = sorted(p.relative_to(tmp).as_posix() for p in tmp.rglob("*"))

            # 1) Dry-run with omitted --output / --output-dir
            dry_stdout = io.StringIO()
            with (
                patch.object(runner, "write_report", wraps=runner.write_report) as write_spy,
                contextlib.redirect_stdout(dry_stdout),
            ):
                rc_dry = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                ])

            self.assertEqual(rc_dry, 0)
            self.assertEqual(write_spy.call_count, 0)
            dry_report = json.loads(dry_stdout.getvalue())
            self.assertEqual(dry_report["run_status"], "dry_run_ok")
            self.assertEqual(len(dry_report["cases"]), 7)
            self.assertEqual(runner.scan_target_files(target), target_before)
            self.assertEqual(sorted(p.relative_to(tmp).as_posix() for p in tmp.rglob("*")), tmp_files_before)

            # 2) Mocked --live with omitted --output / --output-dir
            live_stdout = io.StringIO()
            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": "TEST_OMITTED_OUT_KEY"}, clear=False),
                patch.object(runner, "write_report", wraps=runner.write_report) as write_spy,
                contextlib.redirect_stdout(live_stdout),
            ):
                rc_live = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(manifest_path),
                    "--live",
                ])

            self.assertEqual(rc_live, 0)
            self.assertEqual(write_spy.call_count, 0)
            live_report = json.loads(live_stdout.getvalue())
            self.assertEqual(live_report["run_status"], "completed")
            self.assertIs(live_report["live_executed"], True)
            self.assertEqual(live_report["actual_call_count"], 7)
            self.assertEqual(len(live_report["cases"]), 7)
            self.assertEqual(runner.scan_target_files(target), target_before)
            self.assertEqual(sorted(p.relative_to(tmp).as_posix() for p in tmp.rglob("*")), tmp_files_before)

    def test_r5_pre_run_blocked_with_write_report_oserror_emits_stdout_and_exits_2(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            target = self._create_temp_target(tmp)
            out_file = tmp / "blocked_out" / "report.json"

            stdout_buf = io.StringIO()
            with (
                patch.object(runner, "write_report", side_effect=OSError("simulated_write_error")),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = runner.main([
                    "--target",
                    str(target),
                    "--manifest",
                    str(tmp / "missing-manifest.json"),
                    "--live",
                    "--output",
                    str(out_file),
                ])

            self.assertEqual(rc, 2)
            self.assertFalse(out_file.exists())
            report = json.loads(stdout_buf.getvalue())
            self.assertEqual(report["run_status"], "blocked")
            self.assertEqual(report["block_reason"], "manifest_missing")
            self.assertEqual(report["report_write_error"], "report_write_failed")


if __name__ == "__main__":
    unittest.main()
