from contextlib import closing, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from model_selector import cli
from model_selector.core import InvalidInput, POLICY_VERSION

ROOT = Path(__file__).resolve().parents[1]


def task_digest(task):
    return hashlib.sha256(json.dumps(task, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def seed_v1_db(state_path, rows):
    """Create a legacy v1 assignments SQLite DB with exact (task_id, digest, result) rows."""
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(state_path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS assignments "
            "(task_id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL)"
        )
        for task_id, digest, result_json in rows:
            db.execute("INSERT INTO assignments VALUES (?, ?, ?)", (task_id, digest, result_json))
    state_path.chmod(0o600)


def read_db_rows(state_path):
    with closing(sqlite3.connect(state_path)) as db:
        return db.execute(
            "SELECT task_id, digest, result FROM assignments ORDER BY task_id"
        ).fetchall()


def make_v1_assigned_result(task, catalog, profile_id="fast", *, live=False):
    profile = next(p for p in catalog["profiles"] if p["id"] == profile_id)
    fallbacks = [p for p in catalog["profiles"] if p["id"] != profile_id]

    def public(p):
        return {k: p[k] for k in ("id", "executor", "model", "effort", "environment", "quota_group")}

    result = {
        "task_id": task["task_id"],
        "policy_version": "1",
        "catalog_version": catalog.get("version", "unspecified"),
        "status": "assigned",
        "selection": public(profile),
        "fallbacks": [public(p) for p in fallbacks],
        "reason_codes": ["eligible_profile_meets_rubric"],
        "execution_authorized": False,
        "decision_source": "gemini_api" if live else "fixture",
    }
    if live:
        result["decision_usage"] = {
            "total_input_tokens": 300,
            "total_output_tokens": 12,
            "total_tokens": 312,
        }
    else:
        result["simulation"] = True
    return result


class PolicyResumeTests(unittest.TestCase):
    def setUp(self):
        self.task = json.loads((ROOT / "examples/task.json").read_text())
        self.catalog = json.loads((ROOT / "examples/catalog.json").read_text())
        self.decision = json.loads((ROOT / "examples/decision.json").read_text())

    def test_runner_database_cannot_be_used_as_selector_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "runner.sqlite3"
            out = Path(directory) / "resolved.json"
            with closing(sqlite3.connect(state)) as db:
                db.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, task_id TEXT)")
            before = state.read_bytes()
            with self.assertRaisesRegex(InvalidInput, "not a Model Selector"):
                cli.recommend(self.task, self.catalog, self.decision, state, resolved_output=out)
            self.assertFalse(out.exists())
            self.assertEqual(state.read_bytes(), before)

    def test_v1_fixture_reused_without_calls_or_db_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "assignments.sqlite3"
            # Seed a v1 result selecting "fast" (tier 1) even though v2 decision.json would route to tier 2.
            v1_result = make_v1_assigned_result(self.task, self.catalog, profile_id="fast", live=False)
            raw_v1_result = json.dumps(v1_result)
            seed_v1_db(state, [(self.task["task_id"], task_digest(self.task), raw_v1_result)])
            rows_before = read_db_rows(state)

            with patch("model_selector.cli.route", side_effect=AssertionError("route must not be called")), \
                 patch("model_selector.cli.evaluate", side_effect=AssertionError("evaluate must not be called")), \
                 patch("model_selector.cli.read_api_key", side_effect=AssertionError("read_api_key must not be called")):
                resumed = cli.recommend(
                    self.task,
                    self.catalog,
                    None,
                    state,
                    live=True,
                    key_file=str(Path(directory) / "unused-key"),
                )

            rows_after = read_db_rows(state)
            self.assertEqual(rows_after, rows_before)
            self.assertEqual(resumed["status"], "assigned")
            self.assertEqual(resumed["policy_version"], "1")
            self.assertTrue(resumed["reused"])
            self.assertIs(resumed["execution_authorized"], False)
            self.assertIs(resumed["simulation"], True)
            self.assertEqual(resumed["decision_source"], "fixture")
            self.assertEqual(resumed["selection"], v1_result["selection"])
            self.assertEqual(resumed["fallbacks"], v1_result["fallbacks"])

    def test_v1_live_fixture_preserves_usage_and_source_on_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "assignments.sqlite3"
            v1_result = make_v1_assigned_result(self.task, self.catalog, profile_id="standard", live=True)
            seed_v1_db(state, [(self.task["task_id"], task_digest(self.task), json.dumps(v1_result))])
            rows_before = read_db_rows(state)

            with patch("model_selector.cli.route", side_effect=AssertionError("route must not be called")), \
                 patch("model_selector.cli.evaluate", side_effect=AssertionError("evaluate must not be called")), \
                 patch("model_selector.cli.read_api_key", side_effect=AssertionError("read_api_key must not be called")):
                resumed_offline = cli.recommend(self.task, self.catalog, self.decision, state, live=False)
                resumed_live = cli.recommend(self.task, self.catalog, None, state, live=True)

            self.assertEqual(read_db_rows(state), rows_before)
            for resumed in (resumed_offline, resumed_live):
                self.assertEqual(resumed["policy_version"], "1")
                self.assertTrue(resumed["reused"])
                self.assertEqual(resumed["decision_source"], "gemini_api")
                self.assertEqual(resumed["decision_usage"], v1_result["decision_usage"])
                self.assertNotIn("simulation", resumed)

    def test_new_v4_assignment_stored_with_policy_version_4_alongside_v1_row(self):
        self.assertEqual(POLICY_VERSION, "4")
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "assignments.sqlite3"
            v1_task = dict(self.task, task_id="legacy-v1-task")
            v1_result = make_v1_assigned_result(v1_task, self.catalog, profile_id="fast", live=False)
            raw_v1 = json.dumps(v1_result)
            seed_v1_db(state, [(v1_task["task_id"], task_digest(v1_task), raw_v1)])

            v2_task = dict(self.task, task_id="new-v2-task")
            created = cli.recommend(v2_task, self.catalog, self.decision, state, live=False)
            self.assertEqual(created["status"], "assigned")
            self.assertEqual(created["policy_version"], "4")
            self.assertNotIn("reused", created)
            self.assertIs(created["execution_authorized"], False)

            rows = dict((tid, (dig, res)) for tid, dig, res in read_db_rows(state))
            self.assertEqual(set(rows), {"legacy-v1-task", "new-v2-task"})
            self.assertEqual(rows["legacy-v1-task"], (task_digest(v1_task), raw_v1))
            stored_v2 = json.loads(rows["new-v2-task"][1])
            self.assertEqual(stored_v2["policy_version"], "4")
            self.assertEqual(stored_v2["selection"]["id"], "standard")

            with patch("model_selector.cli.route", side_effect=AssertionError("route must not be called")), \
                 patch("model_selector.cli.evaluate", side_effect=AssertionError("evaluate must not be called")), \
                 patch("model_selector.cli.read_api_key", side_effect=AssertionError("read_api_key must not be called")):
                resumed_v2 = cli.recommend(v2_task, self.catalog, None, state, live=True)
            self.assertEqual(resumed_v2["policy_version"], "4")
            self.assertTrue(resumed_v2["reused"])

    def test_non_assigned_v2_results_do_not_mutate_db(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "assignments.sqlite3"
            v1_result = make_v1_assigned_result(self.task, self.catalog, profile_id="fast", live=False)
            seed_v1_db(state, [(self.task["task_id"], task_digest(self.task), json.dumps(v1_result))])
            rows_before = read_db_rows(state)

            uncertain_dist = json.loads(json.dumps(self.decision))
            uncertain_dist["answers"]["complexity"]["probabilities"] = {"0": 0.25, "1": 0.25, "2": 0.25, "3": 0.25}
            unclear_spec = json.loads(json.dumps(self.decision))
            unclear_spec["answers"]["spec_sufficient"]["noul"] = 0.78

            cases = [
                (dict(self.task, task_id="nonassigned-review"), uncertain_dist, "needs_review"),
                (dict(self.task, task_id="nonassigned-clarify"), unclear_spec, "needs_review"),
                (dict(self.task, task_id="nonassigned-decision"), None, "needs_decision"),
                (dict(self.task, task_id="nonassigned-unavail", requested_profile="missing"), None, "unavailable"),
            ]
            for task_case, resp, expected_status in cases:
                res = cli.recommend(task_case, self.catalog, resp, state, live=False)
                self.assertEqual(res["status"], expected_status)
                self.assertEqual(res["policy_version"], "4")
                self.assertEqual(read_db_rows(state), rows_before)

    def test_same_task_id_different_input_rejected_without_overwriting_v1_row(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "assignments.sqlite3"
            v1_result = make_v1_assigned_result(self.task, self.catalog, profile_id="fast", live=False)
            seed_v1_db(state, [(self.task["task_id"], task_digest(self.task), json.dumps(v1_result))])
            rows_before = read_db_rows(state)

            changed_goal = dict(self.task, goal="Updated goal text")
            added_intent = dict(self.task, routing_intent="argon-analysis")

            with patch("model_selector.cli.route", side_effect=AssertionError("route must not be called")), \
                 patch("model_selector.cli.evaluate", side_effect=AssertionError("evaluate must not be called")), \
                 patch("model_selector.cli.read_api_key", side_effect=AssertionError("read_api_key must not be called")):
                for mutated in (changed_goal, added_intent):
                    with self.assertRaisesRegex(InvalidInput, "different input"):
                        cli.recommend(mutated, self.catalog, self.decision, state, live=True)
                    self.assertEqual(read_db_rows(state), rows_before)

    def test_cached_v1_unavailable_variants_return_needs_review_without_calls_or_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "assignments.sqlite3"
            v1_result = make_v1_assigned_result(self.task, self.catalog, profile_id="standard", live=False)
            seed_v1_db(state, [(self.task["task_id"], task_digest(self.task), json.dumps(v1_result))])
            rows_before = read_db_rows(state)

            cat_unavailable = json.loads(json.dumps(self.catalog))
            cat_unavailable["profiles"][1]["availability"] = "unavailable"

            cat_unknown = json.loads(json.dumps(self.catalog))
            cat_unknown["profiles"][1]["availability"] = "unknown"

            cat_removed = json.loads(json.dumps(self.catalog))
            cat_removed["profiles"] = [p for p in cat_removed["profiles"] if p["id"] != "standard"]

            cat_changed_field = json.loads(json.dumps(self.catalog))
            cat_changed_field["profiles"][1]["effort"] = "xhigh"

            cat_missing_tool = json.loads(json.dumps(self.catalog))
            cat_missing_tool["profiles"][1]["tools"] = ["repository"]

            for bad_catalog in (cat_unavailable, cat_unknown, cat_removed, cat_changed_field, cat_missing_tool):
                with patch("model_selector.cli.route", side_effect=AssertionError("route must not be called")), \
                     patch("model_selector.cli.evaluate", side_effect=AssertionError("evaluate must not be called")), \
                     patch("model_selector.cli.read_api_key", side_effect=AssertionError("read_api_key must not be called")):
                    res = cli.recommend(self.task, bad_catalog, None, state, live=True)

                self.assertEqual(res, {
                    "task_id": self.task["task_id"],
                    "status": "needs_review",
                    "reason_codes": ["stored_assignment_no_longer_available"],
                    "previous_selection": v1_result["selection"],
                })
                self.assertNotIn("policy_version", res)
                self.assertNotIn("reused", res)
                self.assertEqual(read_db_rows(state), rows_before)

    def _run_cli(self, argv):
        buf = io.StringIO()
        with patch.object(sys, "argv", ["model_selector"] + argv), redirect_stdout(buf):
            code = cli.main()
        return code, buf.getvalue()

    def test_cli_exit_codes_and_sanitized_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.json"
            cat_path = root / "catalog.json"
            dec_path = root / "decision.json"
            state_path = root / "sub" / "assignments.sqlite3"

            cat_path.write_text(json.dumps(self.catalog))
            dec_path.write_text(json.dumps(self.decision))

            # 1. Exit 0: new v4 assignment via CLI creates private 0600 DB with policy_version "4".
            v2_task = dict(self.task, task_id="cli-v2-task")
            task_path.write_text(json.dumps(v2_task))
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--decision-file", str(dec_path), "--state", str(state_path),
            ])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "assigned")
            self.assertEqual(payload["policy_version"], "4")
            self.assertEqual(state_path.stat().st_mode & 0o777, 0o600)

            # 2. Exit 0: legacy v1 row resumed via CLI --live without calling evaluate/read_api_key.
            v1_task = dict(self.task, task_id="cli-v1-task")
            v1_result = make_v1_assigned_result(v1_task, self.catalog, profile_id="fast", live=False)
            v1_state = root / "v1.sqlite3"
            seed_v1_db(v1_state, [(v1_task["task_id"], task_digest(v1_task), json.dumps(v1_result))])
            task_path.write_text(json.dumps(v1_task))

            with patch("model_selector.cli.evaluate", side_effect=AssertionError("evaluate must not be called")), \
                 patch("model_selector.cli.read_api_key", side_effect=AssertionError("read_api_key must not be called")):
                code, out = self._run_cli([
                    "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                    "--live", "--state", str(v1_state),
                ])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "assigned")
            self.assertEqual(payload["policy_version"], "1")
            self.assertTrue(payload["reused"])

            # 3. Exit 2: non-assigned statuses (needs_review, needs_clarification, needs_decision, unavailable).
            bad_cat_path = root / "bad_catalog.json"
            bad_cat = json.loads(json.dumps(self.catalog))
            bad_cat["profiles"][0]["availability"] = "unavailable"
            bad_cat_path.write_text(json.dumps(bad_cat))
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(bad_cat_path),
                "--state", str(v1_state),
            ])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out)["status"], "needs_review")
            self.assertEqual(json.loads(out)["reason_codes"], ["stored_assignment_no_longer_available"])

            uncertain_dec = json.loads(json.dumps(self.decision))
            uncertain_dec["answers"]["complexity"]["probabilities"] = {"0": 0.25, "1": 0.25, "2": 0.25, "3": 0.25}
            uncertain_dec_path = root / "uncertain_dec.json"
            uncertain_dec_path.write_text(json.dumps(uncertain_dec))
            task_path.write_text(json.dumps(dict(self.task, task_id="cli-needs-review")))
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--decision-file", str(uncertain_dec_path), "--state", str(v1_state),
            ])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out)["status"], "needs_review")

            task_path.write_text(json.dumps(dict(self.task, task_id="cli-needs-clarification", acceptance=[])))
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--state", str(v1_state),
            ])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out)["status"], "needs_clarification")

            task_path.write_text(json.dumps(dict(self.task, task_id="cli-needs-decision")))
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--state", str(v1_state),
            ])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out)["status"], "needs_decision")

            task_path.write_text(json.dumps(dict(self.task, task_id="cli-unavailable", requested_profile="missing")))
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--state", str(v1_state),
            ])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out)["status"], "unavailable")

            # 4. Exit 1: sanitized error on changed digest, provider/key failure, and corrupted state.
            mutated_v1 = dict(v1_task, goal="SENSITIVE_GOAL_TOKEN")
            task_path.write_text(json.dumps(mutated_v1))
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--state", str(v1_state),
            ])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out), {
                "status": "error",
                "reason_codes": ["invalid_input_state_or_provider_failure"],
            })
            self.assertNotIn("SENSITIVE_GOAL_TOKEN", out)
            self.assertNotIn("cli-v1-task", out)

            task_path.write_text(json.dumps(dict(self.task, task_id="cli-live-error")))
            with patch("model_selector.cli.read_api_key", side_effect=ValueError("SECRET_KEY_VALUE")):
                code, out = self._run_cli([
                    "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                    "--live", "--state", str(v1_state),
                ])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out), {
                "status": "error",
                "reason_codes": ["invalid_input_state_or_provider_failure"],
            })
            self.assertNotIn("SECRET_KEY_VALUE", out)

            corrupt_state = root / "corrupt.sqlite3"
            corrupt_state.write_bytes(b"not-a-sqlite-db")
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--state", str(corrupt_state),
            ])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out), {
                "status": "error",
                "reason_codes": ["invalid_input_state_or_provider_failure"],
            })
            self.assertNotIn(str(corrupt_state), out)

    def test_live_non_object_decision_response_raises_invalid_input_without_db_write(self):
        for bad_response in (None, [], "bad", 123):
            with tempfile.TemporaryDirectory() as directory:
                state = Path(directory) / "assignments.sqlite3"
                with patch("model_selector.cli.read_api_key", return_value="dummy-key"), \
                     patch("model_selector.cli.evaluate", return_value=bad_response):
                    with self.assertRaisesRegex(InvalidInput, "JSON object"):
                        cli.recommend(self.task, self.catalog, None, state, live=True)
                self.assertEqual(read_db_rows(state), [])

    def test_cli_live_null_decision_response_exits_1_without_db_write(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.json"
            cat_path = root / "catalog.json"
            state_path = root / "assignments.sqlite3"

            task_path.write_text(json.dumps(dict(self.task, task_id="cli-live-null")))
            cat_path.write_text(json.dumps(self.catalog))

            with patch("model_selector.cli.read_api_key", return_value="dummy-key"), \
                 patch("model_selector.cli.evaluate", return_value=None):
                code, out = self._run_cli([
                    "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                    "--live", "--state", str(state_path),
                ])

            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out), {
                "status": "error",
                "reason_codes": ["invalid_input_state_or_provider_failure"],
            })
            self.assertEqual(read_db_rows(state_path), [])

    def test_offline_none_decision_response_still_returns_needs_decision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "assignments.sqlite3"
            offline_task = dict(self.task, task_id="offline-needs-decision")

            res = cli.recommend(offline_task, self.catalog, None, state_path, live=False)
            self.assertEqual(res["status"], "needs_decision")
            self.assertEqual(res["reason_codes"], ["decision_required"])
            self.assertEqual(read_db_rows(state_path), [])

            task_path = root / "task.json"
            cat_path = root / "catalog.json"
            task_path.write_text(json.dumps(offline_task))
            cat_path.write_text(json.dumps(self.catalog))
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--state", str(state_path),
            ])
            self.assertEqual(code, 2)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "needs_decision")
            self.assertEqual(payload["reason_codes"], ["decision_required"])
            self.assertEqual(read_db_rows(state_path), [])

    def test_readiness_cooldown_invalidates_cached_resume_without_db_mutation_until_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.json"
            cat_path = root / "catalog.json"
            dec_path = root / "decision.json"
            state_path = root / "assignments.sqlite3"
            readiness_path = root / "readiness.local.json"

            task_path.write_text(json.dumps(self.task))
            cat_path.write_text(json.dumps(self.catalog))
            dec_path.write_text(json.dumps(self.decision))

            # Assign initially without readiness overlay.
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--decision-file", str(dec_path), "--state", str(state_path),
            ])
            self.assertEqual(code, 0)
            assigned = json.loads(out)
            self.assertEqual(assigned["status"], "assigned")
            sel = assigned["selection"]
            rows_before = read_db_rows(state_path)

            # Put selected quota_group into cooldown until t=2000.
            code, _ = self._run_cli([
                "update-readiness", "--readiness", str(readiness_path),
                "--event", "quota_429", "--quota-group", sel["quota_group"],
                "--blocked-until", "2000", "--now", "1000",
            ])
            self.assertEqual(code, 0)

            # At now=1500, cached assignment is masked -> needs_review without mutating DB.
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--readiness", str(readiness_path), "--now", "1500",
                "--state", str(state_path),
            ])
            self.assertEqual(code, 2)
            paused = json.loads(out)
            self.assertEqual(paused["status"], "needs_review")
            self.assertEqual(paused["reason_codes"], ["stored_assignment_no_longer_available"])
            self.assertEqual(paused["previous_selection"], sel)
            self.assertEqual(read_db_rows(state_path), rows_before)

            # At now=2000, cooldown expired -> reused=True again.
            code, out = self._run_cli([
                "recommend", "--task", str(task_path), "--catalog", str(cat_path),
                "--readiness", str(readiness_path), "--now", "2000",
                "--state", str(state_path),
            ])
            self.assertEqual(code, 0)
            resumed = json.loads(out)
            self.assertEqual(resumed["status"], "assigned")
            self.assertTrue(resumed["reused"])
            self.assertEqual(resumed["selection"], sel)

    def test_recommend_without_readiness_preserves_legacy_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "assignments.sqlite3"
            res = cli.recommend(self.task, self.catalog, self.decision, state_path, live=False)
            self.assertEqual(res["status"], "assigned")
            self.assertEqual(res["catalog_version"], self.catalog["version"])
            self.assertTrue(res["simulation"])


if __name__ == "__main__":
    unittest.main()
