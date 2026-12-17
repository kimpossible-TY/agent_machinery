import json
from pathlib import Path
import tempfile
import unittest

from model_selector.core import verifier_candidates
from model_selector.readiness import resolve_catalog


class VerifierCandidatesTests(unittest.TestCase):
    def test_role_tools_tiers_and_opengateway_price_order(self):
        source = Path(__file__).resolve().parents[1] / "config/catalog.local.json"
        catalog = json.loads(source.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        # Keep dynamic pricing covered with two eligible fixture providers.
        eco = next(p for p in catalog["profiles"] if p["id"] == "opencode-deepseek-eco")
        other = dict(eco, id="other", model="opengateway/test/other")
        profiles = [eco, other]
        catalog["profiles"].append(other)
        catalog.pop("verifier_routes")
        catalog["routing_preferences"]["code-tester"] = [p["id"] for p in profiles]
        for expensive, cheap in (profiles, list(reversed(profiles))):
            pricing = {"models": {
                p["model"].removeprefix("opengateway/"): {
                    "prompt_per_1m": cost, "completion_per_1m": cost, "cache_read_per_1m": cost,
                } for p, cost in [(expensive, 2), (cheap, 1)]
            }}
            resolved = resolve_catalog(catalog, None, pricing=pricing)
            def select(tools):
                return [p["id"] for p in verifier_candidates(resolved, "code-tester", tools, [2])["candidates"]]
            self.assertEqual(select(["repository", "shell"]), [cheap["id"], expensive["id"]])
            self.assertEqual(select(["unavailable-tool"]), [])


class SpecialtyRoutesTests(unittest.TestCase):
    def setUp(self):
        self.catalog = json.loads((Path(__file__).resolve().parents[1] / "config/catalog.local.json").read_text())
        for profile in self.catalog["profiles"]:
            profile["availability"] = "available"

    def select(self, role, strategy="standard", intent=None, tiers=(2, 3), **kwargs):
        return verifier_candidates(self.catalog, role, ["shell", "repository"], list(tiers),
                                   strategy=strategy, routing_intent=intent, **kwargs)

    def test_standard_and_isolated_testers_follow_the_original_domain(self):
        for role, strategy, intent, expected in [
            ("code-tester", "standard", None, "opencode-ember"),
            ("code-tester", "code-test-isolated", None, "opencode-deepseek-eco"),
            ("code-tester", "code-test-isolated", "math", "codex-sol-62"),
            ("code-reviewer", "standard", "math", "codex-sol-62"),
            ("code-reviewer", "standard", "analysis", "agy-neon-high"),
            ("code-reviewer", "standard", None, "opencode-deepseek-eco"),
            ("docs-auditor", "standard", None, "opencode-ember"),
        ]:
            with self.subTest(role=role, strategy=strategy, intent=intent):
                self.assertEqual(self.select(role, strategy, intent)["candidates"][0]["id"], expected)

    def test_model_alias_without_family_is_not_independent(self):
        sol = next(p for p in self.catalog["profiles"] if p["id"] == "codex-sol-62")
        sol.pop("family")
        result = self.select("code-reviewer", intent="math", worker_profile="codex-sol-62-deep")
        self.assertIn(sol["id"], result["same_worker_family"])
        self.assertNotEqual(result["candidates"][0]["id"], sol["id"])

    def test_worker_family_without_model_or_profile_still_constrains(self):
        sol = next(p for p in self.catalog["profiles"] if p["id"] == "codex-sol-62")
        family = sol.get("family")
        self.assertTrue(family)
        result = self.select("code-reviewer", intent="math", worker_family=family)
        self.assertIn("same_worker_family", result)
        self.assertIn(sol["id"], result["same_worker_family"])

    def test_worker_model_survives_id_reuse_and_missing_family(self):
        neon = next(p for p in self.catalog["profiles"] if p["id"] == "agy-neon-high")
        neon.pop("family")
        result = self.select("code-reviewer", intent="analysis", worker_profile=neon["id"])
        self.assertIn("opencode-neon-high", result["same_worker_family"])
        result = self.select("code-reviewer", intent="analysis", worker_profile=neon["id"],
                             worker_model="gpt-6.2-sol", worker_family="sol")
        self.assertIn("codex-sol-62", result["same_worker_family"])

    def test_egm_domains_and_worker_independence(self):
        def first(intent, worker=None):
            result = self.select("docs-auditor", "egm-docs", intent, worker_profile=worker)
            return {key: order[0] for key, order in result["substeps"].items()}

        self.assertEqual(first("implementation"), {
            "comprehension": "opencode-ember", "style": "opencode-ember",
            "zoom-out": "agy-neon-high", "structural": "agy-neon-high",
            "design": "codex-sol-62", "implementation-readiness": "opencode-deepseek-eco",
            "codebase-details": "opencode-deepseek-eco", "synth": "codex-sol-62-deep",
        })
        math = first("math", "codex-sol-62")
        self.assertEqual(math["codebase-details"], "codex-sol-62")
        self.assertEqual(math["implementation-readiness"], "codex-sol-62")
        self.assertEqual(math["synth"], "agy-neon-xhigh")
        review = self.select("code-reviewer", intent="math", worker_profile="codex-sol-62-deep")
        self.assertEqual(review["candidates"][0]["id"], "agy-neon-high")
        solo = self.select("docs-auditor", "egm-docs", "math", worker_profile="codex-sol-62",
                           blocked_groups=["google-primary"])
        self.assertEqual(solo["substeps"]["synth"][0], "codex-sol-62-deep")

    def test_substep_order_never_expands_authority(self):
        # Exclude a profile from the role, another by tool and two more by group / ID.
        self.catalog["routing_preferences"]["code-reviewer"].remove("agy-neon-xhigh")
        for profile in self.catalog["profiles"]:
            if profile["id"] == "opencode-neon-xhigh":
                profile["tools"] = ["repository"]
        out = self.select("code-reviewer", "code-review-deep", "analysis", (3,),
                          blocked_groups=["chatgpt-primary"], disabled_profiles=["agy-neon-high"])
        for step in ("finder1", "finder2", "synth"):
            self.assertEqual(out["substeps"][step], ["opencode-neon-high", "opencode-openai-sol"])
        empty = self.select("code-reviewer", "code-review-deep", tiers=(3,),
                            blocked_groups=["chatgpt-primary", "google-primary", "openai-api"])
        self.assertEqual(empty["candidates"], [])
        self.assertTrue(all(order == [] for order in empty["substeps"].values()))

    def test_custom_role_accepts_known_egm_lens(self):
        self.catalog["routing_preferences"]["guide-review"] = self.catalog["routing_preferences"]["docs-auditor"]
        self.catalog["verifier_routes"]["guide-review"] = {"egm-docs.comprehension": {"default": "docs-auditor"}}
        result = verifier_candidates(resolve_catalog(self.catalog, None), "guide-review", ["shell"], [2, 3],
                                     strategy="egm-docs")
        self.assertIn("comprehension", result["substeps"])

    def test_unknown_substep_rejected(self):
        with self.assertRaisesRegex(ValueError, "unsupported verifier strategy"):
            verifier_candidates(self.catalog, "code-reviewer", ["shell"], [3], strategy="code-review-deeep")
        steps = self.catalog["verifier_routes"]["code-reviewer"]
        steps["code-review-deep.findre2"] = steps.pop("code-review-deep.finder2")
        with self.assertRaisesRegex(ValueError, "unknown verifier_routes"):
            resolve_catalog(self.catalog, None)

    def test_bad_route_rejected_before_dispatch(self):
        self.catalog["verifier_routes"]["docs-auditor"]["egm-docs.style"]["default"] = "missing"
        with self.assertRaisesRegex(ValueError, "verifier_routes"):
            resolve_catalog(self.catalog, None)


class DiagnosticTailTests(unittest.TestCase):
    def test_missing_file_returns_empty_instead_of_raising(self):
        from model_selector.opencode_stream import diagnostic_tail
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(diagnostic_tail(Path(root) / "missing.log"), "")
