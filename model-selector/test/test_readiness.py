from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from model_selector import cli
from model_selector.core import InvalidInput
from model_selector.readiness import load_readiness, resolve_catalog, update_readiness

ROOT = Path(__file__).resolve().parents[1]


def _resolve_task_planner() -> Path:
    env_bin = os.environ.get("OMB_TASK_PLANNER_BIN") or os.environ.get("TASK_PLANNER_BIN")
    if env_bin:
        return Path(env_bin)
    found = shutil.which("task-planner")
    if found:
        return Path(found)
    for candidate in (
        ROOT.parent / "task-planner" / "bin" / "task-planner",
        ROOT.parent.parent / "task-planner" / "bin" / "task-planner",
    ):
        if candidate.exists():
            return candidate
    return ROOT.parent.parent / "task-planner" / "bin" / "task-planner"


TASK_PLANNER_BIN = _resolve_task_planner()


class ReadinessTests(unittest.TestCase):
    def test_literal_backslash_assignment_reuses_existing_binding(self):
        from unittest.mock import patch
        import sqlite3
        from contextlib import closing
        profile = self.example_catalog["profiles"][0]
        profile["availability"] = "available"
        task = {"task_id": r"legacy\path", "goal": "inspect", "requested_profile": profile["id"],
                "environment": profile["environment"]}
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "assignments.sqlite3"
            with patch.object(cli, "escape_id_text", side_effect=lambda value: value):
                previous = cli.recommend(task, self.example_catalog, None, state)
            self.assertEqual(previous["status"], "assigned")
            current = cli.recommend(task, self.example_catalog, None, state)
            self.assertEqual(current["task_id"], task["task_id"])
            with closing(sqlite3.connect(state)) as db:
                self.assertEqual(db.execute("SELECT task_id FROM assignments").fetchall(), [(task["task_id"],)])
        for invalid in (" ", " x", "x ", 1):
            profile["family"] = invalid
            with self.assertRaises(InvalidInput):
                cli.validate(task, self.example_catalog)

    def test_cli_reports_lock_timeout(self):
        from unittest.mock import patch
        with patch.object(cli, "update_readiness", side_effect=TimeoutError("readiness_lock_timeout")), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["update-readiness", "--readiness", "unused", "--event", "auth_error", "--profile", "test"]), 1)
        self.assertEqual(json.loads(out.getvalue())["reason_codes"], ["readiness_lock_timeout"])

    def test_busy_writer_expires_without_changing_readiness(self):
        import fcntl
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            with path.with_suffix(".json.lock").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with patch("model_selector.readiness_schema.time.monotonic", side_effect=[1, 5]):
                    with self.assertRaisesRegex(TimeoutError, "readiness_lock_timeout"):
                        update_readiness(path, event="quota_429", quota_group="g", blocked_until=100)
                self.assertFalse(path.exists())

    def test_late_auth_failure_does_not_erase_newer_operator_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            update_readiness(rpath, event="set-availability", profile_id="p1",
                             availability="available", verified_by="operator", now=105)
            update_readiness(rpath, event="auth_error", profile_id="p1", now=100)
            row = load_readiness(rpath)
            self.assertEqual(row["profiles"]["p1"]["availability"], "available")
            self.assertEqual(row["profiles"]["p1"]["verified_by"], "operator")
            self.assertEqual(row["profiles"]["p1"]["verified_at"], 105)
            self.assertEqual(row["updated_at"], 105)
            # A genuinely newer auth failure still demotes.
            update_readiness(rpath, event="auth_error", profile_id="p1", now=106)
            row = load_readiness(rpath)
            self.assertEqual(row["profiles"]["p1"]["availability"], "unavailable")
            self.assertIsNone(row["profiles"]["p1"]["verified_at"])

    def test_auth_failure_stamp_blocks_later_arriving_older_success(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            update_readiness(rpath, event="auth_error", profile_id="p1", now=100, reason="auth")
            row = load_readiness(rpath)
            self.assertEqual(row["profiles"]["p1"]["availability"], "unavailable")
            self.assertIsNone(row["profiles"]["p1"]["verified_at"])
            # An older success arriving after the failure must not
            # resurrect the profile: the failure cleared verified_at, so
            # only the availability_changed_at stamp can stop it.
            update_readiness(rpath, event="set-availability", profile_id="p1",
                             availability="available", verified_by="operator", now=90)
            row = load_readiness(rpath)
            self.assertEqual(row["profiles"]["p1"]["availability"], "unavailable")
            # A genuinely newer success still verifies.
            update_readiness(rpath, event="set-availability", profile_id="p1",
                             availability="available", verified_by="operator", now=110)
            row = load_readiness(rpath)
            self.assertEqual(row["profiles"]["p1"]["availability"], "available")
            self.assertEqual(row["profiles"]["p1"]["verified_at"], 110)

    def test_stale_readiness_events_still_validate_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            update_readiness(rpath, event="set-availability", profile_id="p1",
                             availability="available", verified_by="operator", now=100)
            with self.assertRaises(InvalidInput):
                update_readiness(rpath, event="auth_error", profile_id="p1", now=50, reason="   ")
            with self.assertRaises(InvalidInput):
                update_readiness(rpath, event="set-availability", profile_id="p1",
                                 availability="available", verified_by="bogus", now=50)
            with self.assertRaises(InvalidInput):
                update_readiness(rpath, event="set-availability", profile_id="p1",
                                 availability="unavailable", verified_by="bogus", now=50)
            with self.assertRaises(InvalidInput):
                update_readiness(rpath, event="set-availability", profile_id="p1",
                                 availability="unavailable", blocked_until=-1, now=50)
            row = load_readiness(rpath)
            self.assertEqual(row["profiles"]["p1"]["availability"], "available")

    def test_update_readiness_reports_lock_committed_sequence_and_staleness(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            verified = update_readiness(
                rpath, event="set-availability", profile_id="p1",
                availability="available", verified_by="operator", now=105,
            )
            self.assertEqual((verified["applied"], verified["stale"]), (True, False))
            self.assertEqual(verified["availability_seq"], 1)
            stale = update_readiness(rpath, event="auth_error", profile_id="p1", now=100)
            self.assertEqual((stale["applied"], stale["stale"]), (False, True))
            self.assertEqual(stale["availability_seq"], 1)
            self.assertEqual(stale["updated_at"], 105)
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main([
                    "update-readiness", "--readiness", str(rpath),
                    "--event", "auth_error", "--profile", "p1", "--now", "110",
                ]), 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual((payload["applied"], payload["stale"]), (True, False))
            self.assertEqual(payload["availability_seq"], 2)

    def test_check_candidates_pricing_flags_advertise_no_effect(self):
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit):
            cli.main(["check-candidates", "--help"])
        help_text = buf.getvalue()
        self.assertIn("ignored", help_text)
        self.assertIn("--no-opengateway-pricing", help_text)

    def test_resolved_output_must_not_target_readiness_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            lock = Path(directory) / "readiness.local.json.lock"
            with self.assertRaises(InvalidInput):
                cli._check_resolved_output(str(lock), str(rpath))

    def test_resolved_output_must_not_target_sqlite_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "state.sqlite3"
            for suffix in ("-wal", "-shm", "-journal"):
                with self.assertRaises(InvalidInput):
                    cli._check_resolved_output(str(db) + suffix, str(db))
            # The candidate's own sidecar family must not alias an input either.
            lock = Path(str(db) + ".lock")
            with self.assertRaises(InvalidInput):
                cli._check_resolved_output(str(db), str(lock))

    def setUp(self):
        self.local_catalog = json.loads((ROOT / "config/catalog.local.json").read_text(encoding="utf-8"))
        self.example_catalog = json.loads((ROOT / "examples/catalog.json").read_text(encoding="utf-8"))
        self.decision = json.loads((ROOT / "examples/decision.json").read_text(encoding="utf-8"))
        self.task = json.loads((ROOT / "examples/task.json").read_text(encoding="utf-8"))

    def _run_cli(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(argv)
        return code, buf.getvalue()

    def test_unknown_baseline_never_auto_promoted_and_operator_verification_works(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            update_readiness(
                rpath,
                event="set-availability",
                profile_id="agy-neon-high",
                availability="available",
                verified_by="operator",
                now=1000,
            )
            r = load_readiness(rpath)
            resolved = resolve_catalog(self.local_catalog, r, now=1000)
            self.assertIn("+readiness:", resolved["version"])

            by_id = {p["id"]: p for p in resolved["profiles"]}
            self.assertEqual(by_id["agy-neon-high"]["availability"], "available")
            # Every other profile in catalog.local.json stays unknown.
            self.assertEqual(by_id["codex-sol-62"]["availability"], "unknown")
            self.assertEqual(by_id["opencode-deepseek-eco"]["availability"], "unknown")

    def test_unverified_available_promotion_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            with self.assertRaises(InvalidInput):
                update_readiness(
                    rpath,
                    event="set-availability",
                    profile_id="codex-sol-62",
                    availability="available",
                    verified_by=None,
                    now=1000,
                )
            # Direct hand-crafted unverified availability in file is also rejected.
            bad_path = Path(directory) / "bad.json"
            bad_path.write_text(json.dumps({
                "schema_version": 1,
                "updated_at": 1000,
                "profiles": {"codex-sol-62": {"availability": "available"}},
                "quota_groups": {},
            }))
            bad_path.chmod(0o600)
            with self.assertRaises(InvalidInput):
                load_readiness(bad_path)

    def test_quota_429_masks_group_until_expiry_without_promoting_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            # Verify only agy-neon-high; leave opencode-deepseek-eco as unknown.
            update_readiness(
                rpath,
                event="set-availability",
                profile_id="agy-neon-high",
                availability="available",
                verified_by="operator",
                now=1000,
            )
            # Hit 429 on google-primary until 2000.
            update_readiness(
                rpath,
                event="quota_429",
                quota_group="google-primary",
                blocked_until=2000,
                source_run_id="run-1",
                now=1100,
            )
            # A shorter subsequent 429 must NOT shorten blocked_until=2000.
            update_readiness(
                rpath,
                event="quota_429",
                quota_group="google-primary",
                blocked_until=1500,
                source_run_id="run-2",
                now=1200,
            )
            r = load_readiness(rpath)
            self.assertEqual(r["quota_groups"]["google-primary"]["blocked_until"], 2000)

            # During cooldown (now=1999): all google-primary profiles are unavailable.
            masked = resolve_catalog(self.local_catalog, r, now=1999)
            by_id_masked = {p["id"]: p for p in masked["profiles"]}
            self.assertEqual(by_id_masked["agy-neon-high"]["availability"], "unavailable")
            self.assertEqual(by_id_masked["opencode-neon-high"]["availability"], "unavailable")

            # After cooldown (now=2000): agy-neon-high returns to available, unknown stays unknown.
            unmasked = resolve_catalog(self.local_catalog, r, now=2000)
            by_id_unmasked = {p["id"]: p for p in unmasked["profiles"]}
            self.assertEqual(by_id_unmasked["agy-neon-high"]["availability"], "available")
            self.assertEqual(by_id_unmasked["opencode-neon-high"]["availability"], "unknown")

    def test_legacy_sol_probe_does_not_enable_new_model(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "readiness.json"
            for pid in ("codex-sol", "codex-sol-deep"):
                update_readiness(path, event="set-availability", profile_id=pid,
                                 availability="available", verified_by="live_probe", now=1000)
            resolved = resolve_catalog(self.local_catalog, load_readiness(path), now=1001)
            sol = [p["availability"] for p in resolved["profiles"] if p["model"] == "gpt-6.2-sol"]
            self.assertEqual(sol, ["unknown", "unknown"])

    def test_auth_error_demotes_even_after_cooldown_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            update_readiness(
                rpath,
                event="set-availability",
                profile_id="codex-sol-62",
                availability="available",
                verified_by="live_probe",
                now=1000,
            )
            update_readiness(
                rpath,
                event="quota_429",
                quota_group="chatgpt-primary",
                blocked_until=1500,
                now=1100,
            )
            update_readiness(
                rpath,
                event="auth_error",
                profile_id="codex-sol-62",
                now=1200,
            )
            r = load_readiness(rpath)
            resolved = resolve_catalog(self.local_catalog, r, now=3000)
            by_id = {p["id"]: p for p in resolved["profiles"]}
            self.assertEqual(by_id["codex-sol-62"]["availability"], "unavailable")

    def test_symlink_and_loose_permissions_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good = root / "good.json"
            update_readiness(
                good,
                event="set-availability",
                profile_id="codex-sol-62",
                availability="available",
                verified_by="operator",
                now=1000,
            )
            good.chmod(0o644)
            with self.assertRaises(InvalidInput):
                load_readiness(good)
            good.chmod(0o600)

            link = root / "link.json"
            link.symlink_to(good)
            with self.assertRaises(InvalidInput):
                load_readiness(link)
            with self.assertRaises(InvalidInput):
                update_readiness(link, event="quota_429", quota_group="chatgpt-primary", blocked_until=2000, now=1000)

    def test_concurrent_update_readiness_preserves_all_updates(self):
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
            procs = []
            for idx in range(6):
                cmd = [
                    sys.executable, "-B", "-m", "model_selector.cli", "update-readiness",
                    "--readiness", str(rpath),
                    "--event", "quota_429",
                    "--quota-group", f"qg-{idx}",
                    "--blocked-until", str(2000 + idx),
                    "--now", "1000",
                ]
                procs.append(subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            for proc in procs:
                out, err = proc.communicate(timeout=15)
                self.assertEqual(proc.returncode, 0, msg=err or out)

            r = load_readiness(rpath)
            self.assertEqual(set(r["quota_groups"].keys()), {f"qg-{i}" for i in range(6)})
            for idx in range(6):
                self.assertEqual(r["quota_groups"][f"qg-{idx}"]["blocked_until"], 2000 + idx)

    def test_resolve_catalog_cli_compatible_with_task_planner_preflight(self):
        if not TASK_PLANNER_BIN.exists():
            self.skipTest("task-planner binary not installed")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rpath = root / "readiness.local.json"
            resolved_path = root / "resolved-catalog.json"
            plan_path = root / "plan.json"

            # Verify one local profile available.
            code, _ = self._run_cli([
                "update-readiness", "--readiness", str(rpath),
                "--event", "set-availability", "--profile", "agy-neon-high",
                "--availability", "available", "--verified-by", "operator", "--now", "1000",
            ])
            self.assertEqual(code, 0)

            code, _ = self._run_cli([
                "resolve-catalog", "--catalog", str(ROOT / "config/catalog.local.json"),
                "--readiness", str(rpath), "--now", "1000", "--output", str(resolved_path),
            ])
            self.assertEqual(code, 0)

            plan = {
                "schema_version": 1,
                "plan_id": "readiness-preflight-test-v1",
                "project_root": str(root),
                "goal": "Check resolved catalog compatibility",
                "tasks": [
                    {
                        "task_id": "t1",
                        "title": "Run task",
                        "goal": "Edit a file",
                        "depends_on": [],
                        "acceptance": ["File updated"],
                        "verification": ["true"],
                        "write_paths": ["a.txt"],
                        "read_paths": [],
                        "resources": [],
                        "required_tools": ["repository", "shell"],
                        "environment": "local",
                        "role": "worker",
                    }
                ],
            }
            plan_path.write_text(json.dumps(plan), encoding="utf-8")

            ok = subprocess.run(
                [str(TASK_PLANNER_BIN), "preflight", "--plan", str(plan_path), "--catalog", str(resolved_path)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(ok.returncode, 0, msg=ok.stdout + ok.stderr)
            self.assertEqual(json.loads(ok.stdout)["status"], "compatible")

            # Now cool down google-primary and re-resolve -> task-planner preflight blocks!
            code, _ = self._run_cli([
                "update-readiness", "--readiness", str(rpath),
                "--event", "quota_429", "--quota-group", "google-primary",
                "--blocked-until", "2000", "--now", "1200",
            ])
            self.assertEqual(code, 0)
            code, _ = self._run_cli([
                "resolve-catalog", "--catalog", str(ROOT / "config/catalog.local.json"),
                "--readiness", str(rpath), "--now", "1200", "--output", str(resolved_path),
            ])
            self.assertEqual(code, 0)

            blocked = subprocess.run(
                [str(TASK_PLANNER_BIN), "preflight", "--plan", str(plan_path), "--catalog", str(resolved_path)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(blocked.returncode, 2, msg=blocked.stdout + blocked.stderr)
            self.assertEqual(json.loads(blocked.stdout)["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
