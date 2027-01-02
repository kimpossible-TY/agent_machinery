from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from model_selector import cli, core, routing
from model_selector.review_queue import review_queue, valid_assignment

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class MathRoutingTests(unittest.TestCase):
    def test_worker_continuity_respects_pin_and_billing_class(self):
        paid = {"id": "api", "fallback_only": True}
        local, other = {"id": "local"}, {"id": "other"}
        pool = [paid, local, other]
        self.assertEqual(cli.dispatch_order(pool, pool, "api", "local")[0], paid)
        self.assertEqual(cli.dispatch_order(pool, pool, None, "api")[0], local)
        self.assertEqual(cli.dispatch_order(pool, pool, None, "other")[0], other)

    def test_explicit_clock_keeps_implicit_pricing_cache(self):
        with patch.object(cli, "collect_tracked_model_ids", return_value=["one", "two"]), \
                patch.object(cli, "load_pricing_cache") as load:
            entry = {"until_epoch": 1000, "prompt_per_1m": 1, "completion_per_1m": 2}
            load.return_value = {"schema_version": 1, "fetched_at": 950, "ttl_sec": 100,
                                 "models": {"one": entry}}
            self.assertIsNone(cli._resolve_pricing_overlay(self.catalog, self.state, now=999))
            load.return_value["models"]["two"] = entry
            self.assertIsNotNone(cli._resolve_pricing_overlay(self.catalog, self.state, now=999))
            self.assertIsNone(cli._resolve_pricing_overlay(self.catalog, self.state, now=1000))
        self.assertEqual(load.call_args.args[0], self.state.with_name("opengateway_pricing.local.json"))


    def test_snapshot_options_require_each_other(self):
        for option in ("--catalog", "--output"):
            with self.subTest(option=option), patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as error:
                cli.main(["math-readiness", "--now", "1", option, "unused"])
            self.assertEqual(error.exception.code, 2)

    def test_math_readiness_rejects_negative_now(self):
        ready = self.state.parent / "ready.json"
        ready.write_text(json.dumps({"schema_version": 1, "updated_at": 1,
            "profiles": {"p1": {"blocked_until": None}},
            "quota_groups": {"g1": {"blocked_until": None}}}))
        ready.chmod(0o600)
        with redirect_stdout(io.StringIO()) as output:
            rc = cli.main(["math-readiness", "--readiness", str(ready), "--now", "-1"])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(output.getvalue())["reason_codes"],
                         ["invalid_input_state_or_provider_failure"])

    def test_math_candidates_honor_routing_preferences_math(self):
        from model_selector.selection_policy import math_candidates

        def profile(pid):
            return {"id": pid, "executor": "codex", "model": "fixture", "effort": "high",
                    "environment": "local", "quota_group": pid,
                    "tools": ["repository", "shell"], "capability_tier": 3,
                    "availability": "available", "priority": 1, "usage_rank": 1, "latency_rank": 1}

        catalog = {"profiles": [profile("agy-neon-high"), profile("opencode-neon-high"),
                                profile("codex-sol-62")],
                   "routing_preferences": {"math": ["codex-sol-62", "agy-neon-high", "opencode-neon-high"]}}
        self.assertEqual([c["id"] for c in math_candidates(catalog, None, (), ())],
                         ["codex-sol-62", "agy-neon-high", "opencode-neon-high"])
        catalog.pop("routing_preferences")
        self.assertEqual(math_candidates(catalog, None, (), ())[0]["id"], "agy-neon-high")

    def test_unwired_runner_modules_and_duplicate_ranking_absent(self):
        import importlib.util

        for name in ("model_selector.opencode_stream", "model_selector.route_binding",
                     "model_selector.selector_transport"):
            self.assertIsNone(importlib.util.find_spec(name), name)
        from model_selector import catalog_schema, readiness_schema
        for attr in ("preference_key", "sort_profiles", "normalize_legacy_ranks"):
            self.assertFalse(hasattr(catalog_schema, attr), attr)
        for attr in ("profile_availability_seq", "note_auth_failure",
                     "restore_verified_profiles", "legacy_cooldowns", "record_readiness_event"):
            self.assertFalse(hasattr(readiness_schema, attr), attr)

    def test_cli_cooldown_rejects_invalid_timestamps(self):
        for value in ("-5", "1.5", "true"):
            with self.assertRaises(core.InvalidInput):
                cli._with_cooldowns(None, [("shared", value)], 1000)

    def test_packet_timers_require_nonnegative_integers(self):
        for value in (1500.9, True, -5, "1500", None):
            with self.assertRaises(core.InvalidInput):
                cli._packet_cooldowns({"runtime_cooldowns": {"shared": value}})

    def test_default_clock_reports_candidate_reset(self):
        candidate = {"id": "worker", "quota_group": "shared"}
        packet = {"candidates": [candidate], "task": {}, "assessment": {},
                  "runtime_cooldowns": {"shared": 1500}, "include_quota_resets": True}
        with (patch.object(cli.time, "time", return_value=1000),
              patch.object(cli, "load", side_effect=[packet, self.catalog]),
              patch.object(cli, "current_candidates", side_effect=[[], [candidate]]),
              patch.object(cli, "_resolve_pricing_overlay", side_effect=AssertionError("dispatch pricing")),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(cli.main(["check-candidates", "--packet", "packet", "--catalog", "catalog",
                                       "--no-opengateway-pricing"]), 0)
        self.assertEqual(json.loads(output.getvalue())["quota_resets"], [1500])

    def setUp(self):
        self.enterContext(patch.dict(os.environ, MODEL_SELECTOR_DECISION_ENGINE="1"))
        self.task, self.catalog, self.response = [
            json.loads((EXAMPLES / f"{name}.json").read_text()) for name in ("task", "catalog", "decision")]
        self.answers = self.response["answers"]
        self.state = Path(self.enterContext(TemporaryDirectory())) / "private ? #.sqlite3"

    def route(self):
        return core.route(self.task, self.catalog, self.response)

    def test_snapshot_outputs_must_be_distinct_from_inputs_and_each_other(self):
        catalog = self.state.parent / "catalog.json"
        ready = self.state.parent / "ready.json"
        catalog.write_text(json.dumps(self.catalog))
        original = json.dumps({"schema_version": 1, "updated_at": 1, "profiles": {}, "quota_groups": {}})
        ready.write_text(original)
        output = self.state.parent / "out.json"
        for command, extra in (("math-readiness", ["--output", str(ready)]),
                               ("resolve-catalog", ["--planning-output", str(ready)]),
                               ("resolve-catalog", ["--output", str(output), "--planning-output", str(output)])):
            with redirect_stdout(io.StringIO()):
                rc = cli.main([command, "--catalog", str(catalog), "--readiness", str(ready), "--now", "1", *extra])
            self.assertNotEqual(rc, 0)
            self.assertEqual(ready.read_text(), original)
            self.assertFalse(output.exists())

    def test_simultaneous_first_assignment_reuses_the_created_database(self):
        real_open = os.open
        def race(path, flags, *args, **kwargs):
            if path == self.state and flags & os.O_EXCL and not self.state.exists():
                os.close(real_open(path, flags, 0o600))
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, "open", side_effect=race):
            result = cli.recommend(self.task, self.catalog, self.response, self.state)
        self.assertEqual(result["status"], "assigned")
        self.assertTrue(cli.recommend(self.task, self.catalog, self.response, self.state)["reused"])
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM assignments").fetchone()[0], 1)

    def test_tier_four_from_accepted_score_tolerance_is_reviewable(self):
        self.catalog["profiles"][2]["capability_tier"] = 4
        self.answers["complexity"].update(score=3, probabilities={"0": 0, "1": 0, "2": 0.02, "3": 0.99})
        assignment = cli.recommend(self.task, self.catalog, self.response, self.state)
        self.assertEqual(assignment["assessment"]["minimum_tier"], 4)
        self.assertEqual(assignment["decision_engine"]["status"], "computed")
        queue = review_queue(self.state, limit=1, fixtures=True)
        self.assertEqual(queue["counts"]["invalid"], 0)
        self.assertEqual(queue["items"][0]["minimum_tier"], 4)

    def test_per_profile_recovery_deadlines_are_bound_to_the_assignment(self):
        self.task["routing_intent"] = "math"
        self.catalog["profiles"].append(dict(self.catalog["profiles"][2], id="peer", quota_group="peer"))
        readiness = dict(schema_version=1, updated_at=1000, quota_groups={},
                         profiles={"standard": {"blocked_until": 1200}, "peer": {"blocked_until": 1500}})
        assigned = cli.recommend(self.task, self.catalog, self.response, self.state, readiness=readiness, now=1000)
        with closing(sqlite3.connect(self.state)) as db:
            digest = db.execute("SELECT digest FROM assignments").fetchone()[0]
        self.assertEqual(assigned["deferred_fallback_resets"], {"standard": 1200, "peer": 1500})
        self.assertTrue(valid_assignment(self.task["task_id"], digest, assigned))
        assigned["deferred_fallback_resets"] = {"standard": 1500, "peer": 1200}
        self.assertFalse(valid_assignment(self.task["task_id"], digest, assigned))

    def test_resolved_output_cannot_replace_assignment_db(self):
        cli.recommend(self.task, self.catalog, self.response, self.state)
        original = self.state.read_bytes()
        alias = self.state.with_name("alias")
        alias.hardlink_to(self.state)
        for path in (self.state, alias, Path(str(self.state) + "-wal")):
            with self.assertRaisesRegex(cli.InvalidInput, "resolved_output_conflicts"):
                cli.recommend(self.task, self.catalog, None, self.state, resolved_output=path)
            self.assertEqual(self.state.read_bytes(), original)

    def test_math_order_without_readiness_on_first_and_cached_response(self):
        self.task.update(routing_intent="math")
        for response in (self.response, None):
            result = cli.recommend(self.task, self.catalog, response, self.state)
            candidates = [result["selection"], *result["fallbacks"]]
            self.assertEqual(result["candidate_order"], [c["id"] for c in candidates])

    def test_implementation_excludes_disabled_assignments_before_recovery(self):
        self.task.update(routing_intent="implementation", goal="Implement a new parser")
        first = self.route()
        candidate = first["selection"]
        packet = {"task": self.task, "assessment": first["assessment"], "candidates": [candidate],
                  "disabled_profiles": [candidate["id"]], "include_quota_resets": True}
        with patch.object(cli, "load", side_effect=[packet, self.catalog]), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["check-candidates", "--packet", "packet", "--catalog", "catalog"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["quota_resets"], [])

    def test_inferred_implementation_waits_for_recovery(self):
        self.catalog["infer_intent"] = True
        self.task.update(goal="Implement a new parser")
        readiness = {"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                     "profiles": {c["id"]: {"blocked_until": 1200} for c in self.catalog["profiles"]}}
        result = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=1000)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["quota_resets"], [1200])

    def test_no_automatic_math_wait_for_tier_zero(self):
        self.task.update(routing_intent="math", goal="Fix typo")
        for profile in self.catalog["profiles"]:
            profile["capability_tier"] = 0
        readiness = {"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                     "profiles": {c["id"]: {"blocked_until": 1200} for c in self.catalog["profiles"]}}
        result = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=1000)
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result.get("quota_resets"))

    def test_wait_for_math_candidate_meeting_risk_floor(self):
        self.task.update(routing_intent="math", goal="Recover saved data after a database rollback")
        readiness = {"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                     "profiles": {c["id"]: {"blocked_until": 1300 if c["capability_tier"] == 3 else 1200}
                                  for c in self.catalog["profiles"]}}
        result = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=1000)
        self.assertEqual(result["quota_resets"], [1300])

    def test_gui_assignment_keeps_recovering_gui_peer(self):
        self.task.update(routing_intent="math")
        self.answers["needs_visual"]["noul"] = 0.5
        _, standard, deep = self.catalog["profiles"][:3]
        standard["tools"].append("gui")
        self.catalog["profiles"].append(dict(standard, id="peer"))
        self.catalog["profiles"] = [standard, self.catalog["profiles"][-1], deep]
        readiness = {"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                     "profiles": {"peer": {"blocked_until": 1200}, "deep": {"blocked_until": 1300}}}
        result = cli.recommend(self.task, self.catalog, self.response, self.state, readiness=readiness, now=1000)
        self.assertEqual(result["quota_resets"], [1200])
        self.assertEqual([c["id"] for c in result["deferred_fallbacks"]], ["peer"])

    def test_assignment_retains_inferred_domain_after_catalog_change(self):
        self.task.update(goal="Prove convergence for this PDE", requested_profile="fast")
        self.catalog["infer_intent"] = True
        first = cli.recommend(self.task, self.catalog, None, self.state)
        self.catalog["infer_intent"] = False
        second = cli.recommend(self.task, self.catalog, None, self.state)
        self.assertTrue(first["fallbacks"])
        self.assertEqual(second["fallbacks"], first["fallbacks"])

    def test_job_requirement_filters_only_the_codebase_lens(self):
        self.catalog["profiles"][1]["executor"] = "opencode"
        self.catalog["routing_preferences"] = {"docs-auditor": ["fast", "standard"]}
        result = core.verifier_candidates(self.catalog, "docs-auditor", ["shell"], [1, 2],
                                          strategy="egm-docs", required_jobs=True)
        self.assertEqual(result["substeps"]["codebase-details"], ["standard"])
        self.assertEqual(len(result["candidates"]), 2)

    def test_cooling_primary_precedes_temporary_paid_selection_in_dispatch_order(self):
        self.task.update(goal="Prove convergence for this PDE")
        self.catalog["infer_intent"] = True
        self.catalog["profiles"][2]["fallback_only"] = True
        readiness = {"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                     "profiles": {"standard": {"blocked_until": 1500}}}
        for now in (1000, 1500):
            with patch.object(cli.time, "time", side_effect=[now, 1800, 1800, 1800]):
                result = cli.recommend(self.task, self.catalog, self.response, self.state, readiness=readiness)
            with closing(sqlite3.connect(self.state)) as db:
                digest, row = db.execute("SELECT digest, result FROM assignments").fetchone()
            self.assertTrue(valid_assignment(self.task["task_id"], digest, result))
            self.assertTrue(valid_assignment(self.task["task_id"], digest, json.loads(row)))
            swapped = json.loads(row)
            swapped["fallback_order"] = swapped.pop("candidate_order")
            self.assertFalse(valid_assignment(self.task["task_id"], digest, swapped))
            self.assertEqual(json.loads(row)["selection"]["id"], "deep")
            self.assertEqual(result["selection"]["id"], "deep" if now == 1000 else "standard")
            self.assertEqual(result["candidate_order"], ["standard", "deep"])
            key = "deferred_fallbacks" if now == 1000 else "fallbacks"
            self.assertEqual(result[key][0]["id"], "standard" if now == 1000 else "deep")

        readiness["profiles"]["deep"] = {"availability": "unavailable", "last_error_code": "auth_error"}
        waiting = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=1200)
        self.assertEqual(waiting["quota_resets"], [1500])
        result = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=1600)
        self.assertEqual(result["selection"]["id"], "standard")
        self.assertTrue(valid_assignment(self.task["task_id"], digest, result))
        with closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute("SELECT result FROM assignments").fetchone()[0], row)

        self.catalog["profiles"][2]["model"] = "renamed"
        changed = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=1600)
        self.assertEqual(changed["status"], "needs_review")

    def test_dispatch_demotes_newly_paid_route(self):
        self.task.update(routing_intent="math")
        result = self.route()
        candidates = [result["selection"], *result["fallbacks"]]
        self.assertGreater(len(candidates), 1)
        for profile in self.catalog["profiles"]:
            profile["fallback_only"] = profile["id"] == candidates[0]["id"]
        self.assertEqual(cli.current_candidates(self.task, self.catalog, candidates, result["assessment"]),
                         candidates[1:] + candidates[:1])

    def test_review_pin_waits_without_math_intent(self):
        self.task.update(requested_profile="standard", routing_intent="review")
        readiness = {"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                     "profiles": {"standard": {"blocked_until": 1500}}}
        for now in (1000, 1500, 1200):
            result = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=now)
            if now < 1500:
                self.assertEqual(result["quota_resets"], [1500])
            else:
                self.assertEqual(result["selection"]["id"], "standard")

    def test_outage_of_peer_keeps_cooling_primary_ahead_of_paid_fallback(self):
        self.task.update(routing_intent="math")
        self.catalog["profiles"].append(dict(self.catalog["profiles"][2], id="paid", fallback_only=True))
        first = cli.recommend(self.task, self.catalog, self.response, self.state)
        self.assertIn("paid", [p["id"] for p in first["fallbacks"]])
        readiness = {"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                     "profiles": {"standard": {"blocked_until": 1500},
                                  "deep": {"availability": "unavailable", "last_error_code": "auth_error"}}}
        held = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=1200)
        self.assertEqual(held["quota_resets"], [1500])

    def test_auth_outage_does_not_promote_paid_math_peer(self):
        self.task.update(routing_intent="math")
        self.catalog["profiles"][2]["fallback_only"] = True
        first = cli.recommend(self.task, self.catalog, self.response, self.state)
        self.assertEqual(first["selection"]["id"], "standard")
        readiness = {"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                     "profiles": {"standard": {"availability": "unavailable", "last_error_code": "auth_error"}}}
        held = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=1200)
        self.assertEqual(held["status"], "needs_review")

        packet = {"task": self.task, "assessment": first["assessment"],
                  "candidates": [first["selection"], *first["fallbacks"]], "include_quota_resets": True}
        with (patch.object(cli, "load", side_effect=[packet, self.catalog]),
              patch.object(cli, "load_readiness", return_value=readiness), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(cli.main(["check-candidates", "--packet", "packet", "--catalog", "catalog",
                                       "--readiness", "snapshot", "--now", "1200"]), 0)
        self.assertEqual(json.loads(output.getvalue())["candidates"], [])

        readiness["profiles"]["standard"] = {"availability": "unknown"}
        held = cli.recommend(self.task, self.catalog, None, self.state, readiness=readiness, now=1200)
        self.assertEqual(held["status"], "needs_review")
        packet["candidates"] = [first["selection"], *first["fallbacks"]]
        with (patch.object(cli, "load", side_effect=[packet, self.catalog]),
              patch.object(cli, "load_readiness", return_value=readiness), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(cli.main(["check-candidates", "--packet", "packet", "--catalog", "catalog",
                                       "--readiness", "snapshot", "--now", "1200"]), 0)
        self.assertEqual(json.loads(output.getvalue())["candidates"], [])

        packet.update(assigned_worker_ids=["standard"], candidates=first["fallbacks"])
        for rows in ({"standard": {"availability": "unknown"}}, {}):
            readiness["profiles"] = rows
            catalog = {**self.catalog, "profiles": [
                dict(p, availability="unknown") if p["id"] == "standard" else p
                for p in self.catalog["profiles"]]}
            with (patch.object(cli, "load", side_effect=[packet, catalog]),
                  patch.object(cli, "load_readiness", return_value=readiness), redirect_stdout(io.StringIO()) as output):
                self.assertEqual(cli.main(["check-candidates", "--packet", "packet", "--catalog", "catalog",
                                           "--readiness", "snapshot", "--now", "1200"]), 0)
            self.assertEqual(json.loads(output.getvalue())["candidates"], [])

        packet["assigned_workers"] = [first["selection"]]
        changed = {**self.catalog, "profiles": [
            dict(p, model="replacement") if p["id"] == "standard" else p
            for p in self.catalog["profiles"]]}
        with patch.object(cli, "load", side_effect=[packet, changed]), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["check-candidates", "--packet", "packet", "--catalog", "catalog"]), 0)
        self.assertEqual(json.loads(output.getvalue())["candidates"], [])

        without_shell = {**self.catalog, "profiles": [
            dict(p, tools=["repository"]) if p["id"] == "standard" else p
            for p in self.catalog["profiles"]]}
        with patch.object(cli, "load", side_effect=[packet, without_shell]), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["check-candidates", "--packet", "packet", "--catalog", "catalog"]), 0)
        self.assertEqual(json.loads(output.getvalue())["candidates"], [])

        packet = {"task": self.task, "assessment": first["assessment"], "candidates": first["fallbacks"],
                  "disabled_profiles": ["unassigned-reviewer"]}
        with (patch.object(cli, "load", side_effect=[packet, self.catalog]), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(cli.main(["check-candidates", "--packet", "packet", "--catalog", "catalog"]), 0)
        self.assertEqual(json.loads(output.getvalue())["candidates"], first["fallbacks"])

    def test_cached_math_uses_active_peer_until_primary_recovers(self):
        self.task.update(routing_intent="math")
        def assign(now, profiles):
            return cli.recommend(self.task, self.catalog, self.response, self.state, now=now,
                                 readiness={"schema_version": 1, "updated_at": 1000,
                                            "profiles": profiles, "quota_groups": {}})
        primary = assign(1000, {})["selection"]
        timers = {primary["id"]: {"blocked_until": 1500}}
        active = assign(1100, timers)
        self.assertNotEqual(active["selection"], primary)
        self.assertEqual(active["deferred_fallbacks"], [primary])
        timers[active["selection"]["id"]] = {"blocked_until": 1300}
        self.assertEqual(assign(1100, timers)["quota_resets"], [1300, 1500])
        self.assertEqual(assign(1500, timers)["selection"], primary)

    def test_cached_math_can_rotate_without_a_readiness_file(self):
        self.task.update(routing_intent="math")
        first = cli.recommend(self.task, self.catalog, self.response, self.state)
        primary = next(p for p in self.catalog["profiles"] if p["id"] == first["selection"]["id"])
        primary["availability"] = "unavailable"
        result = cli.recommend(self.task, self.catalog, None, self.state)
        self.assertIn(result["selection"], first["fallbacks"])

    def test_cached_math_order_survives_priority_change(self):
        self.task.update(routing_intent="math")
        self.catalog["routing_preferences"] = {"math": ["standard", "deep"]}
        first = cli.recommend(self.task, self.catalog, self.response, self.state)
        self.catalog["routing_preferences"]["math"].reverse()
        cached = cli.recommend(self.task, self.catalog, self.response, self.state)
        self.assertTrue(cached["reused"])
        self.assertEqual(cached["candidate_order"][0], first["selection"]["id"])
        with patch.object(cli.time, "time", return_value=1234):
            state = cli._with_cooldowns(None, [("g", "1500")], None)
        self.assertEqual(state["updated_at"], 1234)

    def test_explicit_tier_zero_math_keeps_assigned_fallback(self):
        self.task.update(requested_profile="fast", routing_intent="math")
        self.catalog["profiles"][0]["capability_tier"] = 0
        assignment = self.route()
        peers = assignment["fallbacks"]
        self.assertEqual(cli.current_candidates(
            self.task, self.catalog, [*peers, assignment["selection"]], assignment["assessment"],
            fallback_ids=[p["id"] for p in peers])[0], assignment["selection"])
        self.catalog["profiles"][0]["availability"] = "unavailable"
        self.assertTrue(peers)
        self.assertEqual(cli.current_candidates(
            self.task, self.catalog, [assignment["selection"], *peers], assignment["assessment"],
            fallback_ids=[p["id"] for p in peers]), peers)

    def test_default_decision_is_in_the_automatic_route(self):
        with patch.object(routing, "_decide", wraps=routing._decide) as decide:
            result = self.route()
            decide.assert_called_once()
        engine = result["decision_engine"]
        self.assertEqual(engine["status"], "computed")
        self.assertTrue(engine["tier_loss"]["hypothetical"])
        self.assertAlmostEqual(engine["review"]["lower_mass"], .1)
        self.assertEqual(result["assessment"]["minimum_tier"], 2)
        self.assertFalse(result["execution_authorized"])
        self.assertNotIn("probabilities", json.dumps(engine))
        self.assertNotIn(self.task["goal"], json.dumps(result))
        with patch.dict(os.environ, MODEL_SELECTOR_DECISION_ENGINE="off"):
            result.pop("decision_engine")
            self.assertEqual(result, self.route())

    def test_ceil_is_preserved_on_both_sides_of_a_review_boundary(self):
        for extra in (0., .0004, .0444):
            with self.subTest(extra=extra):
                self.answers["complexity"].update(
                    score=2., probabilities={"0": 0., "1": .05, "2": .9 - extra, "3": .05 + extra})
                result = self.route()
                self.assertEqual(result["assessment"]["complexity_tier"], 3 if extra else 2)
                self.assertFalse(result["execution_authorized"])

    def test_floor_never_relaxes_gui_hold_or_tool_filter(self):
        self.task["goal"] = "Recover saved data after a database rollback"
        self.catalog["profiles"][-1]["tools"].append("gui")
        self.answers["needs_visual"]["noul"] = .55
        self.assertEqual(self.route()["reason_codes"], ["visual_uncertain"])
        self.answers["needs_visual"]["noul"] = .9
        result = self.route()
        self.assertTrue(result["assessment"]["requires_gui"])
        self.assertTrue(result["assessment"]["independent_verification_recommended"])
        self.assertEqual(result["selection"]["id"], "deep")
        self.assertEqual(result["fallbacks"], [])
        self.assertIsNone(result["decision_engine"]["review"]["down_kl"])
        self.answers["needs_visual"]["noul"] = .1
        self.catalog["profiles"][-1]["availability"] = "unavailable"
        self.assertEqual(self.route()["reason_codes"], ["no_profile_meets_risk_floor"])
        self.task["required_tools"].append("gui")
        self.assertEqual(self.route()["status"], "unavailable")

    def test_persistence_floor_survives_camel_case_normalization(self):
        self.answers["complexity"] = self.answers["impact"].copy()
        self.task["acceptance"] = ["Preferences survive app restart"]
        for name in ("UserDefaults", "userDefaults", "userdefaults", "User_Defaults",
                     "localStorage", "IndexedDB", "SQLite"):
            with self.subTest(name=name):
                self.task["goal"] = "Save preferences in " + name
                result = self.route()
                self.assertEqual(result["assessment"]["impact_tier"], 2)
                self.assertEqual(result["selection"]["id"], "standard")
                self.assertEqual(result["floor_policy"]["reasons"], ["durable_state"])

    def test_documentation_suffix_cannot_remove_an_independent_review(self):
        self.task["goal"] = "Prevent database data loss."
        original = self.route()
        self.task["goal"] += " Update documentation only after tests pass."
        mixed = self.route()
        self.assertEqual(mixed["assessment"], original["assessment"])
        self.assertEqual(mixed["selection"]["id"], "deep")
        self.assertTrue(mixed["assessment"]["independent_verification_recommended"])
        self.assertEqual(mixed["fallbacks"], [])
        self.assertFalse(mixed["execution_authorized"])

    def test_fallback_handles_disagreement_timeout_error_without_losing_floors(self):
        self.task["goal"] = "Restore the saved files after recovery"
        with patch.dict(os.environ, MODEL_SELECTOR_DECISION_ENGINE="0"):
            original = self.route()
        self.assertEqual(original["assessment"]["minimum_tier"], 3)
        broken = dict(tier=2, axes=[dict(tier=2), dict(tier=1)])
        for behavior, reason in ((dict(side_effect=TimeoutError), "timeout"),
                                 (dict(side_effect=RuntimeError("private")), "engine_error"),
                                 (dict(return_value=broken), "tier_disagreement")):
            with self.subTest(reason=reason), patch.object(routing, "_decide", **behavior):
                result = self.route()
                self.assertEqual(result.pop("decision_engine")["reason"], reason)
                self.assertEqual(result, original)
        with patch.object(routing.time, "monotonic", side_effect=[0., .101]):
            self.assertEqual(self.route()["decision_engine"]["reason"], "timeout")

    def test_manual_pin_missing_distribution_and_spec_hold_do_not_invoke_engine(self):
        with patch.object(routing, "_run", side_effect=AssertionError):
            with patch.dict(self.task, requested_profile="fast", goal="Recovery"):
                self.assertEqual(self.route()["selection"]["id"], "fast")
            with patch.dict(self.answers["spec_sufficient"], noul=.6):
                self.assertEqual(self.route()["status"], "needs_review")
            del self.answers["impact"]["probabilities"]
            self.assertEqual(self.route()["reason_codes"], ["score_distribution_missing"])

    def test_information_remains_a_hold_without_calls_or_saved_assignments(self):
        self.answers["complexity"]["confidence"] = .1
        with patch.object(cli, "evaluate", side_effect=AssertionError):
            result = cli.recommend(self.task, self.catalog, self.response, self.state)
        self.assertEqual(result["status"], "needs_review")
        self.assertTrue(result["simulation"])
        self.assertNotIn("selection", result)
        info = result["decision_engine"]["information"]
        self.assertTrue(info["advisory_only"])
        self.assertEqual(set(info["net_value"]), {"rejudge", "evidence", "clarify"})
        self.assertEqual(review_queue(self.state, limit=1, fixtures=True)["counts"]["eligible"], 0)
        with patch("model_selector.advice.information", side_effect=TimeoutError):
            self.assertEqual(self.route()["status"], "needs_review")
        self.answers["needs_visual"]["noul"] = .4
        self.assertNotIn("decision_engine", self.route())

    def test_positive_rejudgment_value_never_dispatches_a_second_request(self):
        self.catalog["profiles"] = self.catalog["profiles"][:2]
        self.answers["spec_sufficient"]["noul"] = .85
        self.answers["complexity"].update(
            score=1.2, confidence=.2, probabilities={"0": 0., "1": .9, "2": 0., "3": .1})
        with patch.object(cli, "read_api_key", return_value=""), patch.object(
                cli, "evaluate", return_value=self.response) as provider:
            result = cli.recommend(self.task, self.catalog, None, self.state, live=True)
        provider.assert_called_once()
        info = result["decision_engine"]["information"]
        self.assertTrue(info["unanimous"])
        self.assertEqual(info["suggestion"], "rejudge")
        self.assertGreater(info["net_value"]["rejudge"], 0.)
        self.assertEqual(result["status"], "needs_review")
        self.assertNotIn("selection", result)
        self.assertEqual(review_queue(self.state, limit=1)["items"], [])

    def test_recheck_pre_floor_rows_cannot_bypass_verification_or_silently_reassign(self):
        self.task["goal"] = "Implement access control"
        # A legacy assignment can have a suitable profile but no review recommendation.
        old = cli.recommend(self.task, self.catalog, self.response, self.state)
        for key in ("decision_engine", "review_checksum", "floor_policy"):
            del old[key]
        old["assessment"].update(impact_tier=1, independent_verification_recommended=False)
        self.assertEqual(cli.current_candidates(self.task, self.catalog, [old["selection"]], old["assessment"]), [])
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE assignments SET result=?", (json.dumps(old),))
        before = self.state.read_bytes()
        with patch.object(cli, "evaluate", side_effect=AssertionError):
            held = cli.recommend(self.task, self.catalog, None, self.state, live=True)
        self.assertEqual(held["status"], "needs_review")
        self.assertEqual(before, self.state.read_bytes())

    def test_queue_is_read_only_source_separated_and_deterministic(self):
        with patch.object(cli, "read_api_key", return_value=""), patch.object(
                cli, "evaluate", return_value=self.response) as mock:
            for name in ("z", "a", "fixture"):
                task = dict(self.task, task_id=name)
                cli.recommend(task, self.catalog, self.response, self.state, live=name != "fixture")
                self.assertTrue(cli.recommend(task, self.catalog, None, self.state, live=True)["reused"])
            self.assertEqual(mock.call_count, 2)
        snapshot = self.state.read_bytes()
        queue = review_queue(self.state, limit=1)
        self.assertEqual(queue["counts"]["eligible"], 2)
        self.assertEqual(queue["items"][0]["task_id"], "a")
        self.assertFalse(queue["execution_authorized"])
        self.assertNotIn("goal", json.dumps(queue))
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["review-queue", "--state", str(self.state), "--order", "down_kl", "--fixtures"])
        self.assertEqual(code, 0)
        preview = json.loads(out.getvalue())
        self.assertTrue(preview["simulation"])
        self.assertEqual([r["task_id"] for r in preview["items"]], ["fixture"])
        self.assertEqual(self.state.read_bytes(), snapshot)

    def test_rank_signal_precedes_task_id_and_unsupported_kl_is_excluded(self):
        for name, mass in (("second", .1), ("top", .3), ("fixed", 0.)):
            self.answers["complexity"].update(
                score=2., probabilities={"0": 0., "1": mass, "2": 1 - mass, "3": 0.})
            cli.recommend(dict(self.task, task_id=name), self.catalog, self.response, self.state)
        for order, expected in (("lower_mass", ["top", "second", "fixed"]), ("down_kl", ["top", "second"])):
            items = review_queue(self.state, limit=10, fixtures=True, order=order)["items"]
            self.assertEqual([i["task_id"] for i in items], expected)

    def test_read_only_queue_rejects_swaps_and_skips_old_unscored_rows(self):
        with self.assertRaises(sqlite3.OperationalError):
            review_queue(self.state, limit=2)
        self.assertFalse(self.state.exists())
        with self.assertRaises(ValueError):
            review_queue(self.state, limit=0)
        created = cli.recommend(self.task, self.catalog, self.response, self.state)
        created["decision_source"] = "gemini_api"
        del created["simulation"]
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE assignments SET result=?", (json.dumps(created),))
            db.execute("INSERT INTO assignments VALUES ('old','d','{}')")
            db.execute("INSERT INTO assignments VALUES ('broken','d','{')")
        report = review_queue(self.state, limit=15)
        self.assertEqual(report["items"], [])
        self.assertEqual(report["counts"], dict(eligible=0, invalid=2, unscored=1, other_source=0))
        with patch.object(cli, "evaluate", side_effect=AssertionError):
            held = cli.recommend(self.task, self.catalog, None, self.state, live=True)
        self.assertEqual(held["status"], "needs_review")
        self.assertEqual(held["reason_codes"], ["stored_assignment_metadata_mismatch"])
        self.assertFalse(held["execution_authorized"])

    def test_engine_row_cannot_be_relabelled_as_legacy_or_partly_stripped(self):
        created = cli.recommend(self.task, self.catalog, self.response, self.state)
        for key in ("policy_version", "review_checksum", "decision_engine"):
            with self.subTest(key=key):
                changed = dict(created)
                if key == "policy_version":
                    changed[key] = "3"
                else:
                    del changed[key]
                with closing(sqlite3.connect(self.state)) as db, db:
                    db.execute("UPDATE assignments SET result=?", (json.dumps(changed),))
                with patch.object(cli, "evaluate", side_effect=AssertionError):
                    result = cli.recommend(self.task, self.catalog, None, self.state, live=True)
                self.assertEqual(result["status"], "needs_review")
                self.assertNotIn("selection", result)
                self.assertEqual(review_queue(self.state, limit=1, fixtures=True)["counts"]["invalid"], 1)
