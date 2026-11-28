import copy
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from model_selector.core import InvalidInput, route
from model_selector.decision import request_body
from model_selector.revmux import build_review, digest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "examples/revmux"


class RevmuxTests(unittest.TestCase):
    def setUp(self):
        read = lambda p: json.loads(p.read_text())
        self.review = read(FIXTURES / "review.json")
        self.catalog = read(FIXTURES / "catalog.fixture.json")
        self.inventory = read(ROOT / "docs/model-inventory.json")
        self.fixture = read(FIXTURES / "decisions.fixture.json")
        self.body = (FIXTURES / "profile-body.md").read_text()

    def build(self, **kwargs):
        # Tests deliberately vary synthetic tasks; bind their synthetic answers anew.
        self.fixture["review_sha256"] = digest(self.review)
        return build_review(self.review, self.catalog, self.inventory, self.fixture, self.body, **kwargs)

    def score(self, value):
        for entry in self.fixture["decisions"].values():
            for key in ("complexity", "impact"):
                entry["response"]["answers"][key].update(
                    score=value, probabilities={"0": 0, "1": 1, "2": 0, "3": 0})

    def test_complete_preview_preserves_roster_stages_and_body(self):
        result = self.build()
        self.assertEqual(result["status"], "fixture_review_only")
        self.assertEqual([s["slot"] for s in result["slots"]], ["finder:correctness", "finder:reuse-design", "synthesis", "verify"])
        self.assertTrue(result["simulation"])
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["dispatch_authorized"])
        self.assertTrue(result["profile_preview"].endswith(self.body))
        self.assertEqual(result["required_runtime"], {"codex_sandbox": "read-only", "max_parallel": 2, "verify_groups": 1})
        self.assertEqual(sum(s["role"] == "verify" for s in result["slots"]), 1)

    def test_high_xhigh_regression_for_every_preference(self):
        for preference in ("balanced", "quality", "economy"):
            with self.subTest(preference=preference):
                self.review["preference"] = preference
                result = self.build()
                finder = result["slots"][0]
                # Generic policy still picks high; the review policy raises the floor.
                baseline = route(finder["selector_input"], self.catalog, self.fixture["decisions"][finder["slot"]]["response"])
                self.assertEqual(baseline["selection"]["effort"], "high")
                self.assertEqual(finder["routing"]["selection"]["effort"], "xhigh")
                self.assertTrue(all(p["effort"] in ("xhigh", "max") for p in finder["routing"]["fallbacks"]))

    def test_roles_and_lenses_change_selection_and_evaluator_context(self):
        self.score(1)
        self.review["finders"][0]["lenses"] = ["docs", "comments"]
        result = self.build()
        self.assertEqual(result["slots"][0]["routing"]["selection"]["id"], "codex-terra")
        self.assertEqual(result["slots"][1]["routing"]["selection"]["id"], "codex-sol")
        self.assertEqual(result["slots"][2]["routing"]["selection"]["id"], "codex-terra")
        self.assertEqual(result["slots"][3]["routing"]["selection"]["id"], "codex-sol")
        self.assertIn("docs, comments", request_body(result["slots"][0]["selector_input"])["input"])

    def test_synthesis_high_tail_and_verify_escalate(self):
        for entry in self.fixture["decisions"].values():
            entry["response"]["answers"]["complexity"].update(score=1, probabilities={"0": .7, "1": 0, "2": 0, "3": .3})
        result = self.build()
        self.assertEqual([s["routing"]["selection"]["effort"] for s in result["slots"]], ["xhigh"] * 4)

    def test_explicit_effort_cannot_silently_downgrade(self):
        self.review["finders"][0]["requested_effort"] = "high"
        result = self.build()
        self.assertEqual(result["slots"][0]["routing"]["status"], "needs_review")
        self.assertNotIn("profile_preview", result)
        self.review["finders"][0]["requested_effort"] = "xhigh"
        self.assertEqual(self.build()["status"], "fixture_review_only")
        self.review["finders"][0]["requested_effort"] = "max"
        self.assertEqual(self.build()["slots"][0]["routing"]["status"], "unavailable")
        self.assertNotIn("profile_preview", self.build())

    def test_unknown_availability_and_quota_block_entire_preview(self):
        for p in self.catalog["profiles"]:
            p["availability"] = "unknown"
        result = self.build()
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(all(s["routing"]["status"] == "unavailable" for s in result["slots"]))
        self.assertNotIn("profile_preview", result)
        for p in self.catalog["profiles"]:
            p["availability"] = "available"
        self.review["blocked_quota_groups"] = ["chatgpt-primary"]
        self.assertEqual(self.build()["status"], "blocked")

    def test_unsupported_executor_model_and_effort_cannot_be_selected(self):
        for key, value in (("executor", "agy"), ("model", "invented-model"), ("effort", "ultra")):
            with self.subTest(key=key):
                catalog = copy.deepcopy(self.catalog)
                for p in catalog["profiles"]:
                    p[key] = value
                result = build_review(self.review, catalog, self.inventory, self.fixture, self.body)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(len(result["excluded_profiles"]), len(catalog["profiles"]))
                self.assertNotIn("profile_preview", result)

    def test_registry_effort_support_and_status_are_required(self):
        self.inventory["executors"]["codex"]["status"] = "lookup_failed"
        self.assertEqual(self.build()["status"], "blocked")
        self.inventory["executors"]["codex"]["status"] = "observed"
        for m in self.inventory["executors"]["codex"]["models"]:
            m["efforts"] = ["high"]
        result = self.build()
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("profile_preview", result)

    def test_nonassignments_and_upstream_timeout_do_not_fabricate_model(self):
        for status in ("needs_review", "needs_clarification", "needs_decision", "unavailable", "error", "timeout"):
            with self.subTest(status=status):
                self.fixture["decisions"]["verify"] = {"status": status}
                result = self.build()
                self.assertEqual(result["slots"][-1]["routing"]["status"], status)
                self.assertNotIn("selection", result["slots"][-1]["routing"])
                self.assertNotIn("profile_preview", result)

    def test_uncertainty_and_clarity_use_existing_policy(self):
        a = self.fixture["decisions"]["verify"]["response"]["answers"]
        a["complexity"]["confidence"] = .39
        self.assertEqual(self.build()["slots"][-1]["routing"]["status"], "needs_review")
        a["missing_handoff_contents"] = {"type": "noul", "noul": .95, "confidence": .95}
        a["spec_sufficient"]["noul"] = .2
        self.assertEqual(self.build()["slots"][-1]["routing"]["status"], "needs_clarification")

    def test_missing_decision_explicitly_stops(self):
        del self.fixture["decisions"]["synthesis"]
        result = self.build()
        self.assertEqual(result["slots"][2]["routing"]["status"], "needs_decision")
        self.assertNotIn("profile_preview", result)

    def test_elapsed_deadline_discards_completed_selection(self):
        times = iter([0, 0, 2, 2, 2, 2])
        result = self.build(timeout_seconds=1, clock=lambda: next(times))
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(all(s["routing"]["status"] == "timeout" for s in result["slots"]))
        self.assertNotIn("profile_preview", result)

    def test_identity_changes_with_role_scope_effort_and_never_activates_catalog(self):
        before = copy.deepcopy(self.catalog)
        first = self.build()
        self.assertEqual(first["slots"], self.build()["slots"])
        for mutate in (lambda r: r.update(revision="new-diff"),
                       lambda r: r["finders"][0].update(lenses=["docs"]),
                       lambda r: r["finders"][0].update(requested_effort="xhigh")):
            review = copy.deepcopy(self.review)
            mutate(review)
            fixture = copy.deepcopy(self.fixture)
            fixture["review_sha256"] = digest(review)
            result = build_review(review, self.catalog, self.inventory, fixture, self.body)
            self.assertNotEqual(first["slots"][0]["routing"]["task_id"], result["slots"][0]["routing"]["task_id"])
        self.assertEqual(before, self.catalog)

    def test_invalid_contract_and_no_group_level_verify_knob(self):
        for mutate in (lambda r: r["verify"].update(groups=["src"]),
                       lambda r: r["verify"].update(requested_effort="ultra"),
                       lambda r: r["finders"][0].update(name="../escape"),
                       lambda r: r["finders"][0].update(lenses=["unknown"]),
                       lambda r: r["finders"].append(copy.deepcopy(r["finders"][0])),
                       lambda r: r.update(codex_sandbox="danger-full-access")):
            with self.subTest(mutation=mutate):
                review = copy.deepcopy(self.review)
                mutate(review)
                with self.assertRaises(InvalidInput):
                    build_review(review, self.catalog, self.inventory, self.fixture, self.body)

    def test_simulation_marker_is_mandatory_and_no_provider_is_called(self):
        with patch("model_selector.decision.evaluate", side_effect=AssertionError("provider called")), \
             patch("model_selector.credentials.read_api_key", side_effect=AssertionError("key read")):
            self.assertEqual(self.build()["status"], "fixture_review_only")
        self.fixture["simulation"] = False
        with self.assertRaises(InvalidInput):
            self.build()

    def test_changed_review_rejects_stale_decision_bundle(self):
        self.review["revision"] = "different-head"
        with self.assertRaises(InvalidInput):
            build_review(self.review, self.catalog, self.inventory, self.fixture, self.body)

    def test_missing_acceptance_does_not_render_partial_profile(self):
        self.review["synthesis"]["acceptance"] = []
        result = self.build()
        self.assertEqual(result["slots"][2]["routing"]["status"], "needs_clarification")
        self.assertNotIn("profile_preview", result)

    def test_cli_and_failure_exits(self):
        cmd = [sys.executable, "-m", "model_selector.revmux", "--review", str(FIXTURES / "review.json"),
               "--catalog", str(FIXTURES / "catalog.fixture.json"), "--inventory", str(ROOT / "docs/model-inventory.json"),
               "--decisions-file", str(FIXTURES / "decisions.fixture.json"), "--body-file", str(FIXTURES / "profile-body.md")]
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
        ok = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(json.loads(ok.stdout)["status"], "fixture_review_only")
        cmd[cmd.index("--catalog") + 1] = str(ROOT / "config/catalog.local.json")
        blocked = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(blocked.returncode, 2)
        self.assertNotIn("profile_preview", json.loads(blocked.stdout))
        error = subprocess.run(cmd + ["--timeout-seconds", "nan"], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(error.returncode, 1)
        self.assertFalse(json.loads(error.stdout)["dispatch_authorized"])

    @unittest.skipUnless(os.environ.get("REVMUX_TEST_BINARY"), "set REVMUX_TEST_BINARY for config-only real parser test")
    def test_real_revmux_parser_without_model_processes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = root / "config"
            profiles = cfg / "prompts/profiles"
            profiles.mkdir(parents=True)
            preview = self.build()
            (profiles / "selector-test.md").write_text(preview["profile_preview"])
            bindir = root / "bin"
            bindir.mkdir()
            marker = root / "MODEL_WAS_CALLED"
            for name in ("codex", "claude"):
                script = bindir / name
                script.write_text("#!/bin/sh\ntouch " + shlex.quote(str(marker)) + "\nexit 77\n")
                script.chmod(0o700)
            env = {**os.environ, "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", "")}
            cmd = [os.environ["REVMUX_TEST_BINARY"], "--config-dir", str(cfg), "--profile", "selector-test",
                   "--codex-sandbox", "read-only", "--max-parallel", "2", "--verify-groups", "1", "config"]
            completed = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            resolved = json.loads(completed.stdout)
            profile = next(p for p in resolved["profiles"] if p["name"] == "selector-test")
            expected = {s["slot"]: s for s in preview["slots"]}
            self.assertEqual(len(profile["roster"]), len(self.review["finders"]))
            for entry in profile["roster"]:
                slot = expected["finder:" + entry["name"]]
                selected = slot["routing"]["selection"]
                self.assertEqual(entry["lenses"], slot["lenses"])
                for key in ("executor", "model", "effort"):
                    self.assertEqual(entry[key], selected[key])
            self.assertEqual({s["name"] for s in profile["stages"]}, {"synthesis", "verify"})
            for stage in profile["stages"]:
                for key in ("executor", "model", "effort"):
                    self.assertEqual(stage[key], expected[stage["name"]]["routing"]["selection"][key])
            knobs = {k["name"]: k["value"] for k in resolved["knobs"]}
            self.assertEqual(str(knobs["codex-sandbox"]), "read-only")
            self.assertEqual(str(knobs["max-parallel"]), "2")
            self.assertEqual(str(knobs["verify-groups"]), "1")
            self.assertFalse(marker.exists(), "config must not start either model CLI")


if __name__ == "__main__":
    unittest.main()
