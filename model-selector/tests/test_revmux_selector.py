from contextlib import redirect_stdout
import copy
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from model_selector.core import InvalidInput
from model_selector.decision import ENDPOINT, evaluate
from model_selector.revmux import digest
from model_selector.revmux_selector import build_selector_review, main

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "examples/revmux"
NOW = datetime(2026, 11, 13, tzinfo=timezone.utc)


class FakeResponse:
    def __init__(self, response):
        self.raw = json.dumps(response).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit):
        return self.raw[:limit]


class SelectorTransportTests(unittest.TestCase):
    def setUp(self):
        read = lambda p: json.loads(p.read_text())
        self.review = read(FIXTURES / "review.json")
        self.catalog = read(FIXTURES / "catalog.fixture.json")
        self.inventory = read(ROOT / "docs/model-inventory.json")
        self.response = read(FIXTURES / "decisions.fixture.json")["decisions"]["verify"]["response"]
        self.response["usage"] = {"total_input_tokens": 40, "total_tokens": 40, "unexpected": "not exposed"}
        self.body = (FIXTURES / "profile-body.md").read_text()
        self.requests = []
        self.key_reads = 0
        self.bind_readiness()

    def bind_readiness(self):
        # These are deliberately fabricated local claims, never availability discovery.
        self.readiness = {"schema_version": 1, "simulation": True,
            "catalog_sha256": digest(self.catalog), "inventory_sha256": digest(self.inventory),
            "checked_at": (NOW - timedelta(minutes=1)).isoformat(),
            "expires_at": (NOW + timedelta(minutes=14)).isoformat(),
            "profiles": [{"profile_id": p["id"], "profile_sha256": digest(p),
                "checks": {"authentication": True, "quota": True, "repository": True, "shell": True},
                "evidence_id": "fabricated-unit-test-evidence"} for p in self.catalog["profiles"]]}

    def key(self):
        self.key_reads += 1
        return "unit-test-only-no-authentication"

    def provider(self, task, key, timeout):
        return copy.deepcopy(self.response)

    def build(self, **kwargs):
        options = dict(live=True, provider=self.provider, key_loader=self.key, now=lambda: NOW)
        options.update(kwargs)
        return build_selector_review(self.review, self.catalog, self.inventory, self.readiness, self.body, **options)

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        return FakeResponse(self.response)

    def test_actual_rest_adapter_through_mock_http_to_configuration(self):
        opener = type("Opener", (), {"open": self.open})()
        with patch("urllib.request.build_opener", return_value=opener), \
             patch("model_selector.credentials.read_api_key", side_effect=AssertionError("real key read")):
            result = self.build(provider=evaluate)
        self.assertEqual(result["status"], "selector_review_simulation")
        self.assertEqual(result["transport"], "injected_selector_transport")
        self.assertTrue(result["simulation"])
        self.assertFalse(result["execution_candidate"])
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["dispatch_authorized"])
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(self.key_reads, 1)
        self.assertEqual([s["routing"]["selection"]["effort"] for s in result["slots"]], ["xhigh", "xhigh", "high", "xhigh"])
        for request, timeout in self.requests:
            self.assertEqual(request.full_url, ENDPOINT)
            self.assertEqual(request.get_method(), "POST")
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 30)
            body = json.loads(request.data)
            self.assertEqual(set(json.loads(body["input"])), {"goal", "acceptance", "required_tools"})
            self.assertNotIn("unit-test-only", request.data.decode())
        self.assertIn("Read-only review role: finder", json.loads(self.requests[0][0].data)["input"])
        self.assertNotIn("unit-test-only", json.dumps(result))
        self.assertNotIn("unexpected", result["slots"][0]["routing"]["decision_usage"])

    def test_explicit_opt_in_is_required_before_loading_key(self):
        result = self.build(live=False)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason_codes"], ["live_opt_in_required"])
        self.assertEqual(self.key_reads, 0)

    def test_simulated_inputs_cannot_enter_default_live_transport(self):
        with patch("model_selector.revmux_selector.read_api_key", side_effect=AssertionError("real key read")), \
             patch("model_selector.revmux_selector.evaluate", side_effect=AssertionError("network used")):
            result = self.build(provider=None, key_loader=None)
        self.assertEqual(result["reason_codes"], ["simulation_input_not_eligible_for_live"])
        self.assertNotIn("profile_preview", result)

    def test_unknown_availability_blocks_before_any_key_or_transport(self):
        for p in self.catalog["profiles"]:
            p["availability"] = "unknown"
        self.bind_readiness()
        result = self.build()
        self.assertEqual(result["reason_codes"], ["selector_preflight_blocked"])
        self.assertNotIn("profile_preview", result)
        self.assertEqual(self.key_reads, 0)

    def test_missing_or_failed_readiness_checks_do_not_create_candidates(self):
        for check in ("authentication", "quota", "repository", "shell"):
            with self.subTest(check=check):
                self.bind_readiness()
                for p in self.readiness["profiles"]:
                    p["checks"][check] = False
                self.assertEqual(self.build()["status"], "blocked")
                self.assertEqual(self.key_reads, 0)
        self.readiness["profiles"] = []
        self.assertEqual(self.build()["status"], "blocked")

    def test_readiness_must_match_catalog_inventory_and_profile(self):
        for field in ("catalog_sha256", "inventory_sha256"):
            with self.subTest(field=field):
                self.bind_readiness()
                self.readiness[field] = "stale"
                with self.assertRaises(InvalidInput):
                    self.build()
        self.bind_readiness()
        for item in self.readiness["profiles"]:
            item["profile_sha256"] = "wrong-profile"
        self.assertEqual(self.build()["status"], "blocked")
        self.assertEqual(self.key_reads, 0)

    def test_expired_and_future_readiness_block(self):
        for current in (NOW - timedelta(minutes=5), NOW + timedelta(hours=1)):
            with self.subTest(current=current):
                self.assertEqual(self.build(now=lambda: current)["status"], "blocked")
        self.assertEqual(self.key_reads, 0)

    def test_malformed_timestamps_ttl_and_check_types_are_rejected(self):
        for mutate in (lambda r: r.update(checked_at="2026-11-13T00:00:00"),
                       lambda r: r.update(expires_at=(NOW + timedelta(days=1)).isoformat()),
                       lambda r: r["profiles"][0]["checks"].update(quota="yes"),
                       lambda r: r["profiles"].append(copy.deepcopy(r["profiles"][0]))):
            self.bind_readiness()
            mutate(self.readiness)
            with self.assertRaises((InvalidInput, ValueError)):
                self.build()
        self.assertEqual(self.key_reads, 0)

    def test_profile_support_quota_and_review_floor_checked_before_credentials(self):
        for field, value in (("executor", "agy"), ("model", "not-observed"), ("effort", "ultra"), ("capability_tier", 1)):
            with self.subTest(field=field):
                catalog = copy.deepcopy(self.catalog)
                for p in self.catalog["profiles"]:
                    p[field] = value
                self.bind_readiness()
                self.assertEqual(self.build()["status"], "blocked")
                self.catalog = catalog
        self.bind_readiness()
        self.review["blocked_quota_groups"] = ["chatgpt-primary"]
        self.assertEqual(self.build()["status"], "blocked")
        self.assertEqual(self.key_reads, 0)

    def test_missing_acceptance_stops_whole_review_before_key(self):
        self.review["verify"]["acceptance"] = []
        result = self.build()
        self.assertEqual(result["slots"][-1]["routing"]["status"], "needs_clarification")
        self.assertEqual(self.key_reads, 0)

    def test_uncertainty_clarity_and_late_failure_never_expose_partial_profile(self):
        for answer, key, value, status in (("complexity", "confidence", .3, "needs_review"),
                                           ("spec_sufficient", "noul", .2, "needs_review")):
            with self.subTest(status=status):
                response = copy.deepcopy(self.response)
                response["answers"][answer][key] = value
                calls = []
                def provider(task, token, timeout):
                    calls.append(task)
                    return self.response if len(calls) < 4 else response
                result = self.build(provider=provider)
                self.assertEqual(result["slots"][-1]["routing"]["status"], status)
                self.assertNotIn("profile_preview", result)
                self.assertFalse(result["execution_candidate"])

    def test_provider_errors_timeouts_auth_and_429_abort_without_retry(self):
        for error, expected in ((TimeoutError("private"), "timeout"),
                                (ValueError("decision_http_429"), "error"),
                                (ValueError("decision_http_401"), "error"),
                                (ValueError("decision_http_403"), "error"),
                                (ValueError("decision_network_failure"), "error"),
                                (ValueError("private-upstream-content"), "error")):
            with self.subTest(error=type(error).__name__):
                calls = []
                def provider(*args, **kwargs):
                    calls.append(1)
                    raise error
                result = self.build(provider=provider)
                self.assertEqual(len(calls), 1)
                self.assertEqual(result["slots"][0]["routing"]["status"], expected)
                self.assertNotIn("profile_preview", result)
                self.assertNotIn("private-upstream-content", json.dumps(result))

    def test_real_rest_http_failure_and_connection_timeout_are_blocked(self):
        for error, reason in ((urllib.error.HTTPError(ENDPOINT, 429, "not echoed", {}, None), "selector_rate_limited"),
                              (urllib.error.HTTPError(ENDPOINT, 401, "not echoed", {}, None), "selector_authentication_failed"),
                              (TimeoutError("private transport details"), "selector_network_failure")):
            with self.subTest(reason=reason):
                with patch("urllib.request.build_opener") as opener:
                    opener.return_value.open.side_effect = error
                    result = self.build(provider=evaluate)
                    self.assertEqual(opener.return_value.open.call_count, 1)
                self.assertEqual(result["slots"][0]["routing"]["reason_codes"], [reason])
                if isinstance(error, urllib.error.HTTPError):
                    self.assertTrue(error.closed)
                self.assertNotIn("profile_preview", result)
                self.assertNotIn("private transport details", json.dumps(result))

    def test_truncated_http_body_is_a_network_failure_without_retry(self):
        with patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.side_effect = IncompleteRead(b"partial body")
            result = self.build(provider=evaluate)
            self.assertEqual(opener.return_value.open.call_count, 1)
        self.assertEqual(result["slots"][0]["routing"]["reason_codes"], ["selector_network_failure"])
        self.assertNotIn("partial body", json.dumps(result))

    def test_invalid_probability_response_blocks_and_does_not_retry(self):
        self.response["answers"]["complexity"]["probabilities"] = {"0": float("nan")}
        result = self.build()
        self.assertEqual(result["slots"][0]["routing"]["status"], "error")
        self.assertNotIn("profile_preview", result)

    def test_key_failure_is_safe_and_no_provider_runs(self):
        def no_key():
            raise ValueError("private-key-file-details")
        def no_provider(*args, **kwargs):
            self.fail("provider must not run without a key")
        result = self.build(provider=no_provider, key_loader=no_key)
        self.assertEqual(result["reason_codes"], ["selector_key_unavailable"])
        self.assertNotIn("private-key-file-details", json.dumps(result))

    def test_deadline_before_key_and_after_response(self):
        times = iter([0, 2])
        result = self.build(timeout_seconds=1, clock=lambda: next(times))
        self.assertEqual(self.key_reads, 0)
        self.assertNotIn("profile_preview", result)
        times = iter([0, 0, 0, 2])
        result = self.build(timeout_seconds=1, clock=lambda: next(times))
        self.assertEqual(result["slots"][0]["routing"]["status"], "timeout")
        self.assertNotIn("profile_preview", result)

    def test_expiry_during_evaluation_discards_assigned_candidate(self):
        times = iter([NOW, NOW + timedelta(hours=1)])
        result = self.build(now=lambda: next(times))
        self.assertTrue(all(s["routing"]["status"] == "unavailable" for s in result["slots"]))
        self.assertFalse(result["execution_candidate"])
        self.assertNotIn("profile_preview", result)

    def test_dependencies_must_be_injected_together(self):
        with self.assertRaises(InvalidInput):
            self.build(provider=None)

    def test_default_live_branch_candidate_gate_under_pure_mocks_only(self):
        # Tests the boolean gate only, not real authentication/availability/inference.
        self.catalog["simulation"] = False
        self.bind_readiness()
        self.readiness["simulation"] = False
        with patch("model_selector.revmux_selector.read_api_key", return_value="test-only"), \
             patch("model_selector.revmux_selector.evaluate", side_effect=self.provider):
            result = self.build(provider=None, key_loader=None)
        self.assertEqual(result["status"], "selector_review_candidate")
        self.assertTrue(result["execution_candidate"])
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["dispatch_authorized"])
        self.assertIn("NOT AUTHORIZED", result["profile_preview"])

    def test_cli_input_to_real_rest_adapter_uses_mock_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            readiness = Path(tmp) / "readiness.json"
            readiness.write_text(json.dumps(self.readiness))
            args = ["--decision-source", "selector", "--review", str(FIXTURES / "review.json"),
                    "--catalog", str(FIXTURES / "catalog.fixture.json"),
                    "--inventory", str(ROOT / "docs/model-inventory.json"), "--readiness", str(readiness),
                    "--body-file", str(FIXTURES / "profile-body.md"), "--live"]
            output = io.StringIO()
            opener = type("Opener", (), {"open": self.open})()
            with redirect_stdout(output), patch("model_selector.revmux_selector.utc_now", return_value=NOW), \
                 patch("urllib.request.build_opener", return_value=opener):
                status = main(args, provider=evaluate, key_loader=self.key)
            result = json.loads(output.getvalue())
            self.assertEqual(status, 0)
            self.assertEqual(len(self.requests), 4)
            self.assertEqual(result["status"], "selector_review_simulation")
            self.assertFalse(result["execution_candidate"])
            args.remove("--live")
            with redirect_stdout(io.StringIO()), patch("model_selector.revmux_selector.utc_now", return_value=NOW):
                self.assertEqual(main(args, provider=self.provider, key_loader=self.key), 2)
            with redirect_stdout(io.StringIO()), patch("model_selector.revmux_selector.utc_now", return_value=NOW):
                self.assertEqual(main(args + ["--timeout-seconds", "nan"], provider=self.provider, key_loader=self.key), 1)


if __name__ == "__main__":
    unittest.main()
