import io
import json
import os
import runpy
import subprocess
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from inspect import cleandoc
from pathlib import Path
from unittest import mock

from omb_runner.experiments import cli
from omb_runner.experiments import inventory as inventory_mod
from omb_runner.experiments.inventory import MAX_SOURCE_BYTES, inventory, warning_names
from omb_runner.experiments.registry import DATA, Registry, parse_registry, read_json, read_repo_regular_bytes


def _ident(experiment_id, revision=1, project="agent_machinery"):
    return {"project": project, "id": experiment_id, "revision": revision}


class ExperimentInventory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.reg = Registry.load()

    def test_new_and_removed_flags_and_version_change(self):
        source = self.root / "runner/src/omb_runner/review_shadow.py"
        source.parent.mkdir(parents=True)
        config = source.with_name("config.py")
        config.write_text('flag = "OMB_FINDER_SHADOW"\n')
        source.write_text(
            'VERSION = "v2"\n'
            'add_parser("shadow-new")\n# OMB_FAKE_SHADOW\nraise SystemExit()\n'
        )
        other = self.root / "runner/other.py"
        other.write_text('env["OMB_UNKNOWN_SHADOW"]\n')
        report = inventory(self.reg, self.root)
        self.assertEqual({e["marker"] for e in report["unregistered"]}, {"shadow-new", "OMB_UNKNOWN_SHADOW"})
        self.assertIn(_ident("finder-ranking"), report["version_changed"])
        self.assertNotIn(_ident("finder-ranking"), report["missing"])
        self.assertIn(_ident("observer-shadow"), report["missing"])
        self.assertIn(_ident("ops-context"), report["pending_source"])
        source.write_text('VERSION = "mix/ppr-cited-s-0.5@1"\n')
        config.write_text('flag = "disabled"\n')
        self.assertIn(_ident("finder-ranking"), inventory(self.reg, self.root)["missing"])

    def test_profile_is_project_scoped_and_scan_reports_gaps(self):
        (self.root / "broken.py").write_text("not valid!")
        (self.root / "link.py").symlink_to(self.root / "broken.py")
        profile = {
            "missing_ledger": "warn",
            "invariant_rules": [{"name": "new", "enforcement": "warn", "when_paths": [], "commands": []}],
        }
        with self.assertRaises(ValueError):
            inventory(self.reg, self.root, profile=profile)
        report = inventory(self.reg, self.root, profile=profile, project="lagrangian")
        self.assertEqual(report["unscanned"], ["broken.py", "link.py"])
        self.assertEqual(report["profile"]["unregistered"], ["invariant_rules.new"])
        self.assertEqual(report["profile"]["matched"], ["missing_ledger"])
        self.assertEqual(len(report["profile"]["no_longer_warn"]), 7)
        self.assertIn(
            "missing_ledger",
            inventory(self.reg, self.root, profile=profile, project="another")["profile"]["unregistered"],
        )

    def test_marker_attribution_requires_declared_source_file(self):
        dashboard = self.root / "runner/src/omb_runner/dashboard.py"
        dashboard.parent.mkdir(parents=True)
        dashboard.write_text('env["OMB_DECISION_REPORT"]\n')
        other = self.root / "runner/other.py"
        other.write_text('add_parser("shadow")\nenv["OMB_REVIEW_CAPTURE"]\n')
        report = inventory(self.reg, self.root)
        self.assertIn(_ident("selector-dashboard"), report["missing"])
        self.assertIn(_ident("review-capture"), report["pending_source"])
        unregistered = {item["marker"]: item["files"] for item in report["unregistered"]}
        self.assertEqual(unregistered.get("shadow"), ["runner/other.py"])
        self.assertEqual(unregistered.get("OMB_REVIEW_CAPTURE"), ["runner/other.py"])

    def test_central_flags_match_separate_implementations_and_version(self):
        package = self.root / "runner/src/omb_runner"
        package.mkdir(parents=True)
        finder = package / "review_shadow.py"
        capture = package / "review_capture.py"
        worker = package / "review_worker.py"
        convergence = package / "review_convergence.py"
        config = package / "config.py"
        cli_runner = package / "cli_runner.py"
        finder.write_text('VERSION = "mix/ppr-cited-s-0.5@1"\n')
        capture.write_text('TABLE = "review_rounds"\nREQUEST = {"shadow": True}\n')
        worker.write_text('def run(request):\n    return request["shadow"]\n')
        convergence.write_text(
            'class ShadowRound:\n    pass\n'
            'class ShadowRoundObservation:\n    pass\n'
            'class ShadowReport:\n    pass\n'
        )
        config.write_text(
            'VERSION = "other"\n'
            'def from_env(env):\n'
            '    return env.get("OMB_FINDER_SHADOW"), env.get("OMB_REVIEW_CAPTURE")\n'
        )
        cli_runner.write_text(
            'def worker_env(env):\n'
            '    for key in ("OMB_REVIEW_CAPTURE", "OMB_FINDER_SHADOW"):\n'
            '        env.pop(key, None)\n'
        )
        unrelated = package / "other.py"
        unrelated.write_text('flag = "OMB_REVIEW_CAPTURE"\n')
        subprocess.run(["git", "-C", str(self.root), "add", "runner"], check=True)

        report = inventory(self.reg, self.root, project="agent_machinery")
        finder_id, capture_id = _ident("finder-ranking"), _ident("review-capture")
        capture_v2_id = _ident("review-capture", 2)
        convergence_id = _ident("review-convergence")
        self.assertNotIn(finder_id, report["missing"])
        self.assertNotIn(capture_id, report["missing"])
        self.assertNotIn(capture_v2_id, report["missing"])
        self.assertNotIn(convergence_id, report["missing"])
        self.assertNotIn(finder_id, report["version_changed"])
        self.assertEqual(report["unregistered"], [
            {"marker": "OMB_REVIEW_CAPTURE", "files": ["runner/src/omb_runner/other.py"]},
        ])

        finder.write_text('VERSION = "other"\n')
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertEqual(report["version_changed"], [finder_id])
        self.assertNotIn(finder_id, report["missing"])

        capture.unlink()
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(capture_id, report["missing"])
        self.assertNotIn(capture_id, report["pending_source"])
        self.assertEqual(report["unregistered"][0]["files"], ["runner/src/omb_runner/other.py"])

        config.unlink()
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(finder_id, report["missing"])
        self.assertNotIn(finder_id, report["pending_source"])
        self.assertEqual(report["version_changed"], [finder_id])
        self.assertEqual(report["unregistered"], [
            {"marker": "OMB_REVIEW_CAPTURE", "files": ["runner/src/omb_runner/other.py"]},
        ])

    def test_marker_sources_combine_declarations_and_report_scan_gaps(self):
        row = {
            **self.reg.resolve("agent_machinery", "finder-ranking"),
            "source": "finder.py",
            "marker_sources": ["config.py", "arguments.py"],
            "entry_points": ["OMB_FINDER_SHADOW", "--shadow-finder"],
        }
        reg = Registry(parse_registry({
            "schema_version": 1, "manager": "Experiment Manager", "entries": [row],
        }), self.reg.policy)
        (self.root / "finder.py").write_text('VERSION = "mix/ppr-cited-s-0.5@1"\n')
        (self.root / "config.py").write_text('flag = "OMB_FINDER_SHADOW"\n')
        arguments = self.root / "arguments.py"
        arguments.write_text('parser.add_argument("--shadow-finder")\n')
        report = inventory(reg, self.root)
        for field in ("missing", "pending_source", "version_changed", "unregistered", "unscanned"):
            self.assertEqual(report[field], [], msg=field)

        arguments.write_text("def broken(\n")
        report = inventory(reg, self.root)
        self.assertEqual(report["unscanned"], ["arguments.py"])
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["unregistered"], [])

    def test_profile_contract_defaults_null_lists_and_cli_errors(self):
        self.assertEqual(warning_names({}), {"missing_ledger"})
        self.assertEqual(
            warning_names({"invariant_rules": None, "companion_path_rules": None}),
            {"missing_ledger"},
        )
        default_report = inventory(self.reg, self.root, profile={}, project="lagrangian")
        self.assertEqual(default_report["profile"]["matched"], ["missing_ledger"])
        self.assertEqual(len(default_report["profile"]["no_longer_warn"]), 7)

        bad_profiles = [
            {"missing_ledger": "invalid"},
            {"missing_ledger": None},
            {"invariant_rules": {}},
            {"companion_path_rules": {}},
            {"invariant_rules": [{"name": "r", "enforcement": "bogus", "when_paths": [], "commands": []}]},
            [],
        ]
        for idx, bad in enumerate(bad_profiles):
            profile_path = self.root / f"bad-{idx}.json"
            profile_path.write_text(json.dumps(bad))
            if isinstance(bad, dict):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    warning_names(bad)
            stderr = io.StringIO()
            with self.subTest(cli_bad=bad), redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = cli.main(
                    ["inventory", "--repo", str(self.root), "--profile", str(profile_path), "--project", "lagrangian"]
                )
            self.assertEqual(code, 2)
            payload = json.loads(stderr.getvalue())
            self.assertFalse(payload["execution_authorized"])
            self.assertNotIn(str(profile_path), payload["error"])

    def test_reject_subdirectory_repo_root(self):
        subdir = self.root / "model-selector"
        subdir.mkdir()
        (subdir / "mod.py").write_text("x = 1\n")
        with self.assertRaises(ValueError):
            inventory(self.reg, subdir)
        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            code = cli.main(["inventory", "--repo", str(subdir)])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(stderr.getvalue())["execution_authorized"])

    def test_project_scope_applies_without_profile(self):
        report = inventory(self.reg, self.root, project="lagrangian")
        self.assertEqual(report["project"], "lagrangian")
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["pending_source"], [])
        self.assertEqual(report["version_changed"], [])
        self.assertIsNone(report["profile"])
        with self.assertRaises(ValueError):
            inventory(self.reg, self.root, project="")
        with self.assertRaises(ValueError):
            inventory(self.reg, self.root, project="BAD!")

    def test_revision_identities_distinguish_multiple_revisions(self):
        raw = {
            "schema_version": 1,
            "manager": "Experiment Manager",
            "entries": [
                self.reg.resolve("agent_machinery", "finder-ranking", 1),
                {**self.reg.resolve("agent_machinery", "finder-ranking", 1), "revision": 2},
            ],
        }
        reg = Registry(parse_registry(raw), self.reg.policy)
        report = inventory(reg, self.root)
        self.assertEqual(
            report["pending_source"],
            [_ident("finder-ranking", 1), _ident("finder-ranking", 2)],
        )

    def test_shadow_scope_markers_are_compared_independently(self):
        source = self.root / "model-selector/src/model_selector/ops/evaluation.py"
        source.parent.mkdir(parents=True)
        source.write_text(
            'scope_selector = "scope=selector"\n'
            'scope_acceptance = "scope=acceptance"\n'
            'scope_egm = "scope=egm"\n'
            'weekly = "weekly_shadow"\n'
            'cli = "--shadow"\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        for experiment_id in ("ops-shadow-selector", "ops-shadow-acceptance", "ops-shadow-egm"):
            self.assertNotIn(_ident(experiment_id), report["missing"])
        source.write_text(
            'scope_selector = "scope=selector"\n'
            'scope_egm = "scope=egm"\n'
            'weekly = "weekly_shadow"\n'
            'cli = "--shadow"\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("ops-shadow-acceptance"), report["missing"])
        self.assertNotIn(_ident("ops-shadow-egm"), report["missing"])
        self.assertNotIn(_ident("ops-shadow-selector"), report["missing"])

    def test_shadow_review_subcommands_are_compared_independently(self):
        source = self.root / "model-selector/src/model_selector/ops/domains/arguments.py"
        source.parent.mkdir(parents=True)

        source.write_text(
            'cmds = ("shadow-review acceptance", "shadow-review egm")\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertNotIn(_ident("shadow-review-acceptance"), report["missing"])
        self.assertNotIn(_ident("shadow-review-egm"), report["missing"])
        self.assertEqual(report["unregistered"], [])

        source.write_text(
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=("acceptance", "egm"))\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertNotIn(_ident("shadow-review-acceptance"), report["missing"])
        self.assertNotIn(_ident("shadow-review-egm"), report["missing"])
        self.assertEqual(report["unregistered"], [])

        source.write_text(
            '"""math"""\n'
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=("acceptance", "egm"))\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("shadow-review-math"), report["missing"])

        source.write_text(
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=("acceptance", "egm", "math"))\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
            self.assertNotIn(_ident(experiment_id), report["missing"])
        self.assertEqual(report["unregistered"], [])

        source.write_text(
            'cmds = ("decision-ops shadow-review acceptance", "decision-ops shadow-review egm", "shadow-review extra")\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertNotIn(_ident("shadow-review-acceptance"), report["missing"])
        self.assertNotIn(_ident("shadow-review-egm"), report["missing"])
        self.assertEqual(
            {item["marker"]: item["files"] for item in report["unregistered"]},
            {"shadow-review extra": ["model-selector/src/model_selector/ops/domains/arguments.py"]},
        )

    def test_excluded_or_ignored_registered_python_sources_report_scan_gaps(self):
        finder = self.root / "runner/src/omb_runner/review_shadow.py"
        finder.parent.mkdir(parents=True)
        finder.write_text('VERSION = "mix/ppr-cited-s-0.5@1"\nflag = "OMB_FINDER_SHADOW"\n')

        with mock.patch.object(inventory_mod, "_inventory_paths", return_value=([], set(), set())):
            report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn("runner/src/omb_runner/review_shadow.py", report["unscanned"])
        self.assertNotIn(_ident("finder-ranking"), report["missing"])
        self.assertNotIn(_ident("finder-ranking"), report["pending_source"])
        self.assertNotIn(_ident("finder-ranking"), report["version_changed"])

        (self.root / ".gitignore").write_text("runner/src/omb_runner/review_shadow.py\n")
        replay = self.root / "runner/validation/2026-12-18-finder-scope/replay_shadow.py"
        replay.parent.mkdir(parents=True)
        replay.write_text("x = 1\n")
        readme = self.root / "linters/math-agent-linter/test/benchmark/README.md"
        readme.parent.mkdir(parents=True)
        readme.write_text("# benchmark\n")
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn("runner/src/omb_runner/review_shadow.py", report["unscanned"])
        self.assertIn("runner/validation/2026-12-18-finder-scope/replay_shadow.py", report["unscanned"])
        self.assertNotIn("linters/math-agent-linter/test/benchmark/README.md", report["unscanned"])

    def test_git_log_blocks_signature_program_execution(self):
        source = self.root / "runner/src/omb_runner/review_shadow.py"
        source.parent.mkdir(parents=True)
        source.write_text('flag = "OMB_FINDER_SHADOW"\n')
        marker = self.root / "gpg_called"
        fake_gpg = self.root / "fake_gpg.sh"
        fake_gpg.write_text(f"#!/bin/sh\necho called > {marker}\nexit 0\n")
        fake_gpg.chmod(0o755)
        subprocess.run(["git", "-C", str(self.root), "add", str(source.relative_to(self.root))], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "gpg.program", str(fake_gpg)], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "log.showSignature", "true"], check=True)
        subprocess.run(
            [
                "git", "-C", str(self.root),
                "-c", "user.name=test", "-c", "user.email=test@example.com",
                "commit", "-qm", "signed baseline",
            ],
            check=True,
        )
        raw = subprocess.check_output(["git", "-C", str(self.root), "cat-file", "-p", "HEAD"]).decode()
        head, body = raw.split("\n\n", 1)
        signed = (
            head
            + "\ngpgsig -----BEGIN PGP SIGNATURE-----\n dummy\n -----END PGP SIGNATURE-----\n\n"
            + body
        )
        new_oid = subprocess.check_output(
            ["git", "-C", str(self.root), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=signed.encode(),
        ).decode().strip()
        subprocess.run(["git", "-C", str(self.root), "update-ref", "HEAD", new_oid], check=True)
        source.unlink()

        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertFalse(marker.exists())
        self.assertIn(_ident("finder-ranking"), report["missing"])

    def test_git_log_blocks_partial_clone_lazy_fetch(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            origin = td / "origin"
            origin.mkdir()
            subprocess.run(["git", "init", "-q", str(origin)], check=True)
            subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowfilter", "true"], check=True)
            subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowanysha1inwant", "true"], check=True)
            (origin / "a.py").write_text("x = 1\n")
            subprocess.run(["git", "-C", str(origin), "add", "a.py"], check=True)
            subprocess.run(
                ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "c1"],
                check=True,
            )
            (origin / "b.py").write_text("y = 2\n")
            subprocess.run(["git", "-C", str(origin), "add", "b.py"], check=True)
            subprocess.run(
                ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "c2"],
                check=True,
            )

            clone = td / "clone"
            subprocess.run(
                ["git", "clone", "-q", "--filter=tree:0", "--no-checkout", f"file://{origin}", str(clone)],
                check=True,
            )
            objects_dir = clone / ".git/objects"
            before = sorted(p.relative_to(objects_dir) for p in objects_dir.rglob("*") if p.is_file())
            with self.assertRaises(subprocess.CalledProcessError):
                inventory(self.reg, clone, project="agent_machinery")
            after = sorted(p.relative_to(objects_dir) for p in objects_dir.rglob("*") if p.is_file())
            self.assertEqual(before, after)

    def test_history_lookup_excludes_present_and_main_sources(self):
        finder = self.root / "runner/src/omb_runner/review_shadow.py"
        finder.parent.mkdir(parents=True)
        finder.write_text('VERSION = "mix/ppr-cited-s-0.5@1"\nflag = "OMB_FINDER_SHADOW"\n')
        seen = []
        original = inventory_mod._integrated_sources

        def record(repo, sources, indexed):
            seen.append(set(sources))
            return original(repo, sources, indexed)

        with mock.patch.object(inventory_mod, "_integrated_sources", side_effect=record):
            inventory(self.reg, self.root, project="agent_machinery")
        self.assertEqual(len(seen), 1)
        queried = seen[0]
        self.assertNotIn("runner/src/omb_runner/review_shadow.py", queried)
        for row in self.reg.entries.values():
            if row["project"] == "agent_machinery" and row["origin"] == "main":
                self.assertNotIn(row["source"], queried)
        self.assertIn("model-selector/src/model_selector/ops/context_study.py", queried)

    def test_project_filter_does_not_use_other_project_aliases(self):
        dashboard = self.root / "runner/src/omb_runner/dashboard.py"
        dashboard.parent.mkdir(parents=True)
        dashboard.write_text('env["OMB_DECISION_REPORT"]\n')
        report = inventory(self.reg, self.root, project="lagrangian")
        markers = {item["marker"]: item["files"] for item in report["unregistered"]}
        self.assertEqual(markers.get("OMB_DECISION_REPORT"), ["runner/src/omb_runner/dashboard.py"])

    def test_source_status_separates_deleted_unintegrated_and_read_failure(self):
        source = self.root / "runner/src/omb_runner/review_shadow.py"
        source.parent.mkdir(parents=True)
        source.write_text('flag = "OMB_FINDER_SHADOW"\n')
        subprocess.run(["git", "-C", str(self.root), "add", str(source.relative_to(self.root))], check=True)
        subprocess.run(
            [
                "git", "-C", str(self.root),
                "-c", "user.name=test", "-c", "user.email=test@example.com",
                "commit", "-qm", "baseline source",
            ],
            check=True,
        )
        source.unlink()
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("finder-ranking"), report["missing"])
        self.assertNotIn(_ident("finder-ranking"), report["pending_source"])
        self.assertNotIn("runner/src/omb_runner/review_shadow.py", report["unscanned"])
        self.assertIn(_ident("ops-context"), report["pending_source"])

        dashboard = self.root / "runner/src/omb_runner/dashboard.py"
        dashboard.write_text('env["OMB_DECISION_REPORT"]\nprint("shadow")\n')
        original = inventory_mod.read_repo_regular_bytes

        def unreadable(repo, rel, limit):
            if rel == "runner/src/omb_runner/dashboard.py":
                raise PermissionError("mock opaque read failure")
            return original(repo, rel, limit)

        with mock.patch.object(inventory_mod, "read_repo_regular_bytes", side_effect=unreadable):
            report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn("runner/src/omb_runner/dashboard.py", report["unscanned"])
        self.assertNotIn(_ident("selector-dashboard"), report["missing"])
        self.assertNotIn(_ident("selector-dashboard"), report["pending_source"])

    def test_registered_version_missing_is_reported(self):
        source = self.root / "runner/src/omb_runner/review_shadow.py"
        source.parent.mkdir(parents=True)
        source.write_text('STRATEGY = "finder"\n')
        source.with_name("config.py").write_text('flag = "OMB_FINDER_SHADOW"\n')
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("finder-ranking"), report["version_changed"])
        self.assertNotIn(_ident("finder-ranking"), report["missing"])

    def test_profile_scope_identity_and_redacted_validation_error(self):
        profile = {
            "invariant_rules": [
                {"name": "same", "scope": "push", "enforcement": "warn", "when_paths": [], "commands": []},
                {"name": "same", "scope": "gating", "enforcement": "warn", "when_paths": [], "commands": []},
            ]
        }
        self.assertEqual(
            warning_names(profile),
            {"missing_ledger", "invariant_rules.same@push", "invariant_rules.same@gating"},
        )
        scoped = {
            "missing_ledger": "warn",
            "invariant_rules": [
                {"name": "reviewer_findings", "scope": "gating", "enforcement": "warn", "when_paths": [], "commands": []}
            ],
        }
        report = inventory(self.reg, self.root, profile=scoped, project="lagrangian")
        self.assertNotIn("invariant_rules.reviewer_findings@gating", report["profile"]["matched"])
        self.assertIn("invariant_rules.reviewer_findings@gating", report["profile"]["unregistered"])
        self.assertIn("invariant_rules.reviewer_findings@push", report["profile"]["no_longer_warn"])

        secret = "secret_rule_should_not_leak"
        for bad in (
            {"invariant_rules": [{"name": secret, "enforcement": "bogus", "when_paths": [], "commands": []}]},
            {"verification_policy": {secret: True}},
        ):
            profile_path = self.root / "bad-secret.json"
            profile_path.write_text(json.dumps(bad))
            stderr = io.StringIO()
            with self.subTest(bad=bad), redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = cli.main(
                    ["inventory", "--repo", str(self.root), "--profile", str(profile_path), "--project", "lagrangian"]
                )
            self.assertEqual(code, 2)
            self.assertNotIn(secret, stderr.getvalue())
            self.assertNotIn(str(profile_path), stderr.getvalue())

    def test_non_utf8_scan_path_produces_valid_utf8_json(self):
        bad_path = b"bad\xff.py".decode("utf-8", "surrogateescape")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(
            inventory_mod, "_inventory_paths", return_value=([bad_path], set(), set())
        ), mock.patch.object(
            inventory_mod,
            "read_repo_regular_bytes",
            return_value=b'print("OMB_UNKNOWN_SHADOW")\n',
        ), redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["inventory", "--repo", str(self.root)])
        self.assertEqual(code, 0, stderr.getvalue())
        payload = json.loads(stdout.getvalue())
        self.assertTrue(any(item["marker"] == "OMB_UNKNOWN_SHADOW" for item in payload["unregistered"]))
        stdout.getvalue().encode("utf-8")

    def test_non_utf8_unscanned_path_produces_valid_utf8_json(self):
        bad_path = b"bad\xff.py".decode("utf-8", "surrogateescape")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(
            inventory_mod, "_inventory_paths", return_value=([bad_path], set(), set())
        ), mock.patch.object(
            inventory_mod,
            "read_repo_regular_bytes",
            side_effect=PermissionError("mock opaque read failure"),
        ), mock.patch.object(
            inventory_mod,
            "repo_path_is_absent",
            return_value=False,
        ), redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["inventory", "--repo", str(self.root)])
        self.assertEqual(code, 0, stderr.getvalue())
        payload = json.loads(stdout.getvalue())
        self.assertEqual(len(payload["unscanned"]), 1)
        self.assertTrue(payload["unscanned"][0].endswith(".py"))
        stdout.getvalue().encode("utf-8")

    def test_git_history_inspection_failure_is_not_swallowed(self):
        source = self.root / "runner/src/omb_runner/review_shadow.py"
        source.parent.mkdir(parents=True)
        source.write_text('flag = "OMB_FINDER_SHADOW"\n')
        subprocess.run(["git", "-C", str(self.root), "add", str(source.relative_to(self.root))], check=True)
        subprocess.run(
            [
                "git", "-C", str(self.root),
                "-c", "user.name=test", "-c", "user.email=test@example.com",
                "commit", "-qm", "baseline source",
            ],
            check=True,
        )
        source.unlink()
        original = inventory_mod._git

        def fail_log(repo, *args):
            if args and args[0] == "log":
                raise subprocess.CalledProcessError(128, ["git", *args])
            return original(repo, *args)

        with mock.patch.object(inventory_mod, "_git", side_effect=fail_log):
            with self.assertRaises(subprocess.CalledProcessError):
                inventory(self.reg, self.root, project="agent_machinery")

    def test_shallow_history_reports_unverifiable_sources_as_unscanned(self):
        finder = self.reg.resolve("agent_machinery", "finder-ranking")
        source = self.root / finder["source"]
        source.parent.mkdir(parents=True)
        registry = Registry(parse_registry({
            "schema_version": 1,
            "manager": "Experiment Manager",
            "entries": [*self.reg.entries.values(), {**finder, "revision": 2, "origin": "main"}],
        }), self.reg.policy)

        def commit(message):
            subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(self.root), "-c", "user.name=test",
                 "-c", "user.email=test@example.com", "commit", "-qm", message],
                check=True,
            )

        readme = self.root / "README"
        readme.write_text("initial commit\n")
        commit("initialize repo")
        source.write_text('flag = "OMB_FINDER_SHADOW"\n')
        commit("integrate finder")
        source.unlink()
        commit("delete finder")
        readme.write_text("later commit\n")
        commit("advance head past deletion")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clone = Path(tmp.name) / "shallow"
        subprocess.run(
            ["git", "clone", "-q", "--depth=1", self.root.as_uri(), str(clone)],
            check=True,
        )
        self.assertEqual(
            subprocess.check_output(["git", "-C", str(clone), "rev-parse", "HEAD"]),
            subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"]),
        )

        relative = source.relative_to(self.root).as_posix()
        full = inventory(registry, self.root, project="agent_machinery")
        self.assertIn(_ident("finder-ranking"), full["missing"])
        self.assertIn(_ident("ops-context"), full["pending_source"])
        shallow = inventory(registry, clone, project="agent_machinery")
        self.assertIn(relative, shallow["unscanned"])
        self.assertIn(_ident("finder-ranking", 2), shallow["missing"])
        for category in ("missing", "pending_source"):
            self.assertNotIn(_ident("finder-ranking"), shallow[category])
            self.assertNotIn(_ident("ops-context"), shallow[category])

        subprocess.run(["git", "-C", str(clone), "fetch", "-q", "--depth=3"], check=True)
        report = inventory(registry, clone, project="agent_machinery")
        self.assertIn(_ident("finder-ranking"), report["missing"])
        self.assertNotIn(relative, report["unscanned"])
        self.assertNotIn(_ident("ops-context"), report["pending_source"])

    def test_shadow_review_choices_bind_to_the_parser_and_domain_argument(self):
        source = self.root / "model-selector/src/model_selector/ops/domains/arguments.py"
        source.parent.mkdir(parents=True)
        source.write_text(
            'DOMAINS: tuple[str, ...] = ("acceptance", "egm", "extra")\n'
            'def register(subparsers):\n'
            '    review = subparsers.add_parser("shadow-review")\n'
            '    domains = subparsers.add_parser("shadow-domains")\n'
            '    domains.add_argument("domain", choices=("selector",))\n'
            '    domains.add_argument("--shadow")\n'
            '    review.add_argument("domain", choices=DOMAINS)\n'
            '    review.add_argument("--output", choices=("math",))\n'
            '    help_text = "shadow-review math"\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertNotIn(_ident("shadow-review-acceptance"), report["missing"])
        self.assertNotIn(_ident("shadow-review-egm"), report["missing"])
        self.assertNotIn(_ident("shadow-domains"), report["missing"])
        self.assertEqual(
            {item["marker"] for item in report["unregistered"]},
            {"shadow-review extra", "shadow-domains selector", "--shadow"},
        )

    def test_shadow_review_choices_use_late_bindings_in_registration_functions(self):
        source = self.root / "model-selector/src/model_selector/ops/domains/arguments.py"
        source.parent.mkdir(parents=True)
        for definition, invocation in [
            (
                'def register(subparsers):\n'
                '    review = subparsers.add_parser("shadow-review")\n'
                '    review.add_argument("domain", choices=DOMAINS)\n',
                'register(subparsers)\n',
            ),
            (
                'class Registrar:\n'
                '    DOMAINS = ("math",)\n'
                '    def register(self, subparsers):\n'
                '        review = subparsers.add_parser("shadow-review")\n'
                '        review.add_argument("domain", choices=DOMAINS)\n',
                'Registrar().register(subparsers)\n',
            ),
            (
                'def register(subparsers):\n'
                '    def add_review():\n'
                '        review = subparsers.add_parser("shadow-review")\n'
                '        review.add_argument("domain", choices=DOMAINS)\n'
                '    DOMAINS = ("acceptance", "egm")\n'
                '    add_review()\n',
                'register(subparsers)\n',
            ),
        ]:
            with self.subTest(definition=definition):
                source.write_text(
                    'import argparse\n' + definition
                    + 'DOMAINS = ("acceptance", "egm")\n'
                    'help_text = "shadow-review math"\n'
                    'parser = argparse.ArgumentParser()\n'
                    'subparsers = parser.add_subparsers()\n' + invocation
                )
                parser = runpy.run_path(str(source))["parser"]
                for domain in ("acceptance", "egm"):
                    self.assertEqual(parser.parse_args(["shadow-review", domain]).domain, domain)
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    parser.parse_args(["shadow-review", "math"])
                self.assertEqual(error.exception.code, 2)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertNotIn(_ident("shadow-review-acceptance"), report["missing"])
                self.assertNotIn(_ident("shadow-review-egm"), report["missing"])
                self.assertIn(_ident("shadow-review-math"), report["missing"])
                self.assertEqual(report["unregistered"], [])

    def test_shadow_registration_with_rebound_closure_dependencies_is_unscanned(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for body in (
            '''
            domains = ("extra",)
            def register():
                review.add_argument("domain", choices=domains)
            register()
            domains = ("acceptance", "egm", "math")
            ''',
            '''
            cfg = SimpleNamespace()
            cfg.scopes = review.add_subparsers(dest="domain")
            register = lambda: cfg.scopes.add_parser("extra")
            register()
            del cfg.scopes
            ''',
            '''
            def register():
                review.add_argument("domain", choices=("extra",))
            register()
            review = subparsers.add_parser("shadow-domains")
            ''',
            '''
            def register():
                review.add_argument("domain", choices=("extra",))
            register()
            del review
            ''',
            '''
            scopes = review.add_subparsers(dest="domain")
            def register():
                scopes.add_parser("extra")
            register()
            del scopes
            ''',
            '''
            def outer():
                domains = ("extra",)
                def register():
                    review.add_argument("domain", choices=domains)
                register()
                domains = ("acceptance", "egm", "math")
            outer()
            ''',
        ):
            with self.subTest(body=body):
                source.write_text(
                    'import argparse\nfrom types import SimpleNamespace\n'
                    'parser = argparse.ArgumentParser()\nsubparsers = parser.add_subparsers()\n'
                    'review = subparsers.add_parser("shadow-review")\n' + cleandoc(body) + '\n'
                )
                parser = runpy.run_path(str(source))["parser"]
                self.assertEqual(parser.parse_args(["shadow-review", "extra"]).domain, "extra")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                self.assertFalse(any(" " in item["marker"] for item in report["unregistered"]))

    def test_shadow_registration_with_cross_scope_writes_is_unscanned(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for body in (
            '''
            domains = ("acceptance", "egm", "math")
            def change_domains():
                global domains
                domains = ("extra",)
            change_domains()
            review.add_argument("domain", choices=domains)
            ''',
            '''
            domains = ("acceptance", "egm", "math")
            class Registrar:
                global domains
                domains = ("extra",)
            review.add_argument("domain", choices=domains)
            ''',
            '''
            def outer():
                domains = ("acceptance", "egm", "math")
                def change_domains():
                    nonlocal domains
                    domains = ("extra",)
                change_domains()
                review.add_argument("domain", choices=domains)
            outer()
            ''',
            '''
            cfg = SimpleNamespace()
            cfg.domains = ("acceptance", "egm", "math")
            def change_domains():
                cfg.domains = ("extra",)
            change_domains()
            review.add_argument("domain", choices=cfg.domains)
            ''',
            '''
            cfg = SimpleNamespace()
            cfg.domains = ("acceptance", "egm", "math")
            def change_domains(holder):
                holder.domains = ("extra",)
            change_domains(cfg)
            review.add_argument("domain", choices=cfg.domains)
            ''',
            '''
            cfg = SimpleNamespace()
            cfg.domains = ("acceptance", "egm", "math")
            _ = [None for cfg.domains in (("extra",),)]
            review.add_argument("domain", choices=cfg.domains)
            ''',
            '''
            cfg = SimpleNamespace()
            cfg.domains = ("acceptance", "egm", "math")
            class Registrar:
                cfg.domains = ("extra",)
                cfg = SimpleNamespace()
            review.add_argument("domain", choices=cfg.domains)
            ''',
            '''
            def outer():
                cfg = SimpleNamespace()
                cfg.domains = ("acceptance", "egm", "math")
                class Registrar:
                    cfg.domains = ("extra",)
                review.add_argument("domain", choices=cfg.domains)
            outer()
            ''',
            '''
            def change_review():
                global review
                review = subparsers.add_parser("shadow-" + "domains")
            change_review()
            review.add_argument("domain", choices=("extra",))
            ''',
        ):
            with self.subTest(body=body):
                source.write_text(
                    'import argparse\nfrom types import SimpleNamespace\n'
                    'parser = argparse.ArgumentParser()\nsubparsers = parser.add_subparsers()\n'
                    'review = subparsers.add_parser("shadow-review")\n' + cleandoc(body) + '\n'
                )
                parser = runpy.run_path(str(source))["parser"]
                command = "shadow-domains" if "change_review" in body else "shadow-review"
                self.assertEqual(parser.parse_args([command, "extra"]).domain, "extra")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                self.assertEqual(report["unregistered"], [])

    def test_top_level_parser_aliases_track_shadow_commands_and_choices(self):
        source = self.root / "arguments.py"
        for declaration, argv, markers in (
            ('sub.add_parser("report", aliases=["shadow-" + "extra"])',
             ["shadow-extra"], {"shadow-extra"}),
            ('review = sub.add_parser(name="report", aliases=["shadow-review", "shadow-audit"])\n'
             'review.add_argument("domain", choices=("extra",))',
             ["shadow-review", "extra"],
             {"shadow-review", "shadow-review extra", "shadow-audit", "shadow-audit extra"}),
            ('review = sub.add_parser("shadow-review", aliases=["shadow-" + "audit"])\n'
             'review.add_subparsers(dest="domain").add_parser("extra", aliases=["other"])',
             ["shadow-audit", "other"],
             {"shadow-review", "shadow-review extra", "shadow-review other",
              "shadow-audit", "shadow-audit extra", "shadow-audit other"}),
            ('review = sub.add_parser("report", aliases=make_aliases())\n'
             'review.add_argument("domain", choices=("extra",))',
             ["shadow-audit", "extra"], None),
            ('review = sub.add_parser("shadow-review", **{"aliases": make_aliases()})\n'
             'review.add_argument("domain", choices=("extra",))',
             ["shadow-review", "extra"], None),
        ):
            with self.subTest(declaration=declaration):
                source.write_text(
                    'import argparse\nparser = argparse.ArgumentParser()\n'
                    'sub = parser.add_subparsers(dest="command")\n'
                    'def make_aliases():\n    return ["shadow-" + "audit"]\n'
                    + declaration + '\n'
                )
                parser = runpy.run_path(str(source))["parser"]
                self.assertEqual(parser.parse_args(argv).command, argv[0])
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertEqual(report["unscanned"], ["arguments.py"] if markers is None else [])
                self.assertEqual({item["marker"] for item in report["unregistered"]}, markers or set())

    def test_unrelated_choices_preserve_explicit_markers(self):
        source = self.root / "model-selector/src/model_selector/ops/domains/arguments.py"
        source.parent.mkdir(parents=True)
        source.write_text(
            'commands = ("decision-ops shadow-review math",)\n'
            'def register(subparsers):\n'
            '    review = subparsers.add_parser("shadow-review")\n'
            '    review.add_argument("--output", choices=("json",))\n'
            '    review = subparsers.add_parser("export")\n'
            '    review.add_argument("domain", choices=("exported",))\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertNotIn(_ident("shadow-review-math"), report["missing"])
        self.assertEqual(report["unregistered"], [])

    def test_prefixed_command_matches_its_registry_entry(self):
        source = self.root / "model-selector/src/model_selector/ops/domains/arguments.py"
        source.parent.mkdir(parents=True)
        source.write_text('command = "decision-ops shadow-domains"\n')
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertNotIn(_ident("shadow-domains"), report["missing"])
        self.assertEqual(report["unregistered"], [])

    def test_bounded_fd_source_read_rejects_oversized_fifo_and_symlink_parent(self):
        oversized = self.root / "big.py"
        oversized.write_bytes(b"a = 1\n" + b" " * (MAX_SOURCE_BYTES + 16))
        with self.assertRaises(ValueError):
            read_repo_regular_bytes(self.root, "big.py", MAX_SOURCE_BYTES)
        regular = self.root / "regular.py"
        regular.write_text("x = 1\n")
        with self.assertRaises(ValueError):
            read_repo_regular_bytes(self.root, "regular.py/", MAX_SOURCE_BYTES)

        real_dir = self.root / "real"
        real_dir.mkdir()
        (real_dir / "nested.py").write_text("x = 1\n")
        sym_dir = self.root / "symdir"
        sym_dir.symlink_to(real_dir)
        with self.assertRaises(OSError):
            read_repo_regular_bytes(self.root, "symdir/nested.py", MAX_SOURCE_BYTES)

        fifo = self.root / "pipe.py"
        fifo.write_text("x = 1\n")
        tracked_sym = self.root / "tracked_sym"
        tracked_sym.mkdir()
        (tracked_sym / "inside.py").write_text("x = 1\n")
        subprocess.run(
            ["git", "-C", str(self.root), "add", "pipe.py", "tracked_sym/inside.py"],
            check=True,
        )
        fifo.unlink()
        os.mkfifo(fifo)
        (tracked_sym / "inside.py").unlink()
        tracked_sym.rmdir()
        tracked_sym.symlink_to(real_dir)
        with self.assertRaises(ValueError):
            read_repo_regular_bytes(self.root, "pipe.py", MAX_SOURCE_BYTES)

        report = inventory(self.reg, self.root)
        self.assertIn("big.py", report["unscanned"])
        self.assertIn("pipe.py", report["unscanned"])
        self.assertIn("tracked_sym/inside.py", report["unscanned"])

        real_fdopen = os.fdopen
        small = self.root / "small.py"
        small.write_text("x = 1\n")
        seen_sizes = []

        def tracking_fdopen(fd, *args, **kwargs):
            stream = real_fdopen(fd, *args, **kwargs)
            orig_read = stream.read

            def bounded_read(size=-1):
                seen_sizes.append(size)
                return orig_read(size)

            stream.read = bounded_read
            return stream

        with mock.patch("omb_runner.experiments.registry.os.fdopen", side_effect=tracking_fdopen):
            self.assertEqual(read_repo_regular_bytes(self.root, "small.py", 16), b"x = 1\n")
        self.assertEqual(seen_sizes, [17])

    def test_shadow_review_choices_are_bidirectional_and_exclude_docstrings(self):
        source = self.root / "model-selector/src/model_selector/ops/domains/arguments.py"
        source.parent.mkdir(parents=True)

        source.write_text(
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=("acceptance", "egm", "extra"))\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertEqual(
            {item["marker"]: item["files"] for item in report["unregistered"]},
            {
                "shadow-review extra": [
                    "model-selector/src/model_selector/ops/domains/arguments.py"
                ]
            },
        )

        source.write_text(
            '"""shadow-review math"""\n'
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=("acceptance", "egm"))\n'
            'other = "math"\n'
            'stale = "shadow-review math"\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertNotIn(_ident("shadow-review-acceptance"), report["missing"])
        self.assertNotIn(_ident("shadow-review-egm"), report["missing"])
        self.assertEqual(report["unregistered"], [])

        source.write_text(
            'subparsers.add_parser("shadow-review").add_argument(\n'
            '    "domain", choices=("acceptance", "egm", "extra"))\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertEqual(
            {item["marker"] for item in report["unregistered"]},
            {"shadow-review extra"},
        )

        source.write_text(
            'SHADOW_REVIEW_DOMAINS = ("acceptance", "egm", "extra")\n'
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=SHADOW_REVIEW_DOMAINS)\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertEqual(
            {item["marker"] for item in report["unregistered"]},
            {"shadow-review extra"},
        )

    def test_sanitized_display_path_does_not_merge_source_identity(self):
        bad_path = b"demo\xff.py".decode("utf-8", "surrogateescape")
        actual = self.root / "demo?.py"
        actual.write_text("x = 1\n")
        row = {**self.reg.resolve("agent_machinery", "finder-ranking", 1), "source": "demo?.py", "version": "v-good"}
        del row["marker_sources"]
        reg = Registry(parse_registry({
            "schema_version": 1,
            "manager": "Experiment Manager",
            "entries": [row],
        }), self.reg.policy)
        contents = {
            "demo?.py": b"x = 1\n",
            bad_path: b'VERSION = "v-good"\nflag = "OMB_FINDER_SHADOW"\n',
        }
        with mock.patch.object(
            inventory_mod, "_inventory_paths", return_value=(["demo?.py", bad_path], set(), set())
        ), mock.patch.object(
            inventory_mod, "read_repo_regular_bytes", side_effect=lambda root, rel, limit: contents[rel]
        ):
            report = inventory(reg, self.root, project="agent_machinery")
        self.assertIn(_ident("finder-ranking"), report["missing"])
        self.assertIn(_ident("finder-ranking"), report["version_changed"])
        self.assertEqual(
            {item["marker"]: item["files"] for item in report["unregistered"]},
            {"OMB_FINDER_SHADOW": ["demo?.py"]},
        )
        json.dumps(report).encode("utf-8")

    def test_warning_rule_identity_keeps_group_name_and_scope_distinct(self):
        profile = {
            "invariant_rules": [
                {"name": "reviewer_findings@push", "scope": "both", "enforcement": "warn", "when_paths": [], "commands": []},
                {"name": "reviewer_findings", "scope": "push", "enforcement": "warn", "when_paths": [], "commands": []},
            ]
        }
        self.assertEqual(len(warning_names(profile)), 3)
        profile["missing_ledger"] = "warn"
        report = inventory(self.reg, self.root, profile=profile, project="lagrangian")
        self.assertIn("invariant_rules.reviewer_findings@push", report["profile"]["matched"])
        self.assertEqual(len(report["profile"]["unregistered"]), 1)
        self.assertIn("reviewer_findings", report["profile"]["unregistered"][0])

        lone = {
            "missing_ledger": "warn",
            "invariant_rules": [
                {"name": "reviewer_findings@push", "scope": "both", "enforcement": "warn", "when_paths": [], "commands": []},
            ],
        }
        report = inventory(self.reg, self.root, profile=lone, project="lagrangian")
        self.assertEqual(report["profile"]["matched"], ["missing_ledger"])
        self.assertEqual(len(report["profile"]["unregistered"]), 1)
        self.assertIn("reviewer_findings", report["profile"]["unregistered"][0])
        self.assertIn("invariant_rules.reviewer_findings@push", report["profile"]["no_longer_warn"])

    def test_shadow_review_nested_subparsers_and_scoping(self):
        source = self.root / "model-selector/src/model_selector/ops/domains/arguments.py"
        source.parent.mkdir(parents=True)

        source.write_text(
            'def register(command):\n'
            '    review = command("shadow-review")\n'
            '    scopes = review.add_subparsers(required=True, dest="scope")\n'
            '    coverage = scopes.add_parser("acceptance", allow_abbrev=False)\n'
            '    search = scopes.add_parser("egm", allow_abbrev=False)\n'
            '    manuscript = scopes.add_parser("math", allow_abbrev=False)\n'
            '    return coverage, search, manuscript\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
            self.assertNotIn(_ident(experiment_id), report["missing"])
        self.assertEqual(report["unregistered"], [])
        self.assertEqual(report["unscanned"], [])

        source.write_text(
            'def register(command):\n'
            '    review = command("shadow-review")\n'
            '    scopes = review.add_subparsers(required=True, dest="scope")\n'
            '    coverage = scopes.add_parser("acceptance", allow_abbrev=False)\n'
            '    preview = scopes.add_parser("preview", allow_abbrev=False)\n'
            '    review.add_argument("--scope", choices=("math",))\n'
            '    coverage.add_argument("domain", choices=UNKNOWN)\n'
            '    other = command("export")\n'
            '    other_scopes = other.add_subparsers(required=True, dest="scope")\n'
            '    other_scopes.add_parser("egm", allow_abbrev=False)\n'
            '    other_scopes.add_parser("math", allow_abbrev=False)\n'
            '    return coverage, preview\n'
            'def sibling(command):\n'
            '    command = "shadow-review"\n'
            '    return command\n'
            'def another(other):\n'
            '    scopes = other.add_subparsers(required=True, dest="scope")\n'
            '    scopes.add_parser("math", allow_abbrev=False)\n'
            'example = "shadow-review math"\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertNotIn(_ident("shadow-review-acceptance"), report["missing"])
        self.assertIn(_ident("shadow-review-egm"), report["missing"])
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertEqual(
            {item["marker"]: item["files"] for item in report["unregistered"]},
            {
                "shadow-review preview": [
                    "model-selector/src/model_selector/ops/domains/arguments.py"
                ]
            },
        )
        self.assertEqual(report["unscanned"], [])

    def test_shadow_review_combined_constant_choices_and_unresolved_declarations(self):
        source = self.root / "model-selector/src/model_selector/ops/domains/arguments.py"
        source.parent.mkdir(parents=True)
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"

        for snippet in (
            'BASE_DOMAINS = ("acceptance", "egm")\n'
            'review = command("shadow-review")\n'
            'review.add_argument("domain", choices=BASE_DOMAINS + ("extra",))\n',
            'FIRST = "acceptance"\n'
            'BASE_DOMAINS = (FIRST, "egm")\n'
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=(*BASE_DOMAINS, "extra"))\n',
            'BASE_DOMAINS = ["acceptance", "egm"]\n'
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=[*BASE_DOMAINS, "extra"])\n',
            'FIRST: str = "acceptance"\n'
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=(FIRST, "egm", "extra"))\n',
        ):
            with self.subTest(snippet=snippet):
                source.write_text(snippet + 'example = "shadow-review math"\n')
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(_ident("shadow-review-math"), report["missing"])
                self.assertNotIn(_ident("shadow-review-acceptance"), report["missing"])
                self.assertNotIn(_ident("shadow-review-egm"), report["missing"])
                self.assertEqual(
                    {item["marker"]: item["files"] for item in report["unregistered"]},
                    {"shadow-review extra": [rel]},
                )
                self.assertEqual(report["unscanned"], [])

        source.write_text(
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=())\n'
            'example = "shadow-review math"\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
            self.assertIn(_ident(experiment_id), report["missing"])
        self.assertEqual(report["unscanned"], [])

        for unresolved_snippet in (
            'from .base import BASE_DOMAINS\n'
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=BASE_DOMAINS + ("extra",))\n',
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain")\n',
            'review = command("shadow-review")\n'
            'scopes = review.add_subparsers(required=True, dest="scope")\n'
            'scopes.add_parser(DYNAMIC_SCOPE)\n',
            'review = command("shadow-review")\n'
            'scopes = review.add_subparsers(required=True, dest="scope")\n'
            'for scope in ("acceptance", "egm"):\n'
            '    scopes.add_parser(scope)\n',
            'def register(command):\n'
            '    review = command("shadow-review")\n'
            '    scopes = review.add_subparsers(required=True, dest="scope")\n'
            '    register_scopes(scopes)\n',
            'def make_scopes(command):\n'
            '    review = command("shadow-review")\n'
            '    return review.add_subparsers(required=True, dest="scope")\n',
        ):
            with self.subTest(unresolved=unresolved_snippet):
                source.write_text(unresolved_snippet + 'example = "shadow-review math"\n')
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
                    self.assertNotIn(_ident(experiment_id), report["missing"])
                self.assertEqual(report["unregistered"], [])

    def test_static_evaluation_limits_mark_file_unscanned(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for snippet in (
            'S = "a"\n' + "S = S + S\n" * 20,
            'D = ["a"]\n' + "D = D + D\n" * 14,
            'T = ("a",)\n' + "T = (*T, *T)\n" * 14,
            'S = "a"\n' + 'S = S + "a"\n' * 3000,
        ):
            with self.subTest(size=len(snippet)):
                source.write_text(snippet)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                self.assertEqual(report["unregistered"], [])
                for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
                    self.assertNotIn(_ident(experiment_id), report["missing"])

    def test_shadow_choices_invalidated_by_container_mutation(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        base = (
            'import argparse\n'
            'parser = argparse.ArgumentParser()\n'
            'subparsers = parser.add_subparsers()\n'
            'DOMAINS = ["acceptance", "math"]\n'
            'review = subparsers.add_parser("shadow-review")\n'
            'review.add_argument("domain", choices=DOMAINS)\n'
        )
        for mutation in (
            'DOMAINS.remove("math")\nDOMAINS.append("egm")\n',
            'DOMAINS[1] = "egm"\ndel DOMAINS[0]\n',
            'ALIAS = DOMAINS\nALIAS.remove("math")\nALIAS.append("egm")\n',
            'DOMAINS.remove("math")\nDOMAINS += ["egm"]\n',
            'DOMAINS.pop()\nDOMAINS.append("egm")\n',
        ):
            with self.subTest(mutation=mutation):
                source.write_text(base + mutation)
                parser = runpy.run_path(str(source))["parser"]
                self.assertEqual(parser.parse_args(["shadow-review", "egm"]).domain, "egm")
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    parser.parse_args(["shadow-review", "math"])
                self.assertEqual(error.exception.code, 2)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                self.assertEqual(report["unregistered"], [])
                for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
                    self.assertNotIn(_ident(experiment_id), report["missing"])

    def test_computed_shadow_command_is_reported_as_observed(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for snippet in (
            'name = "shadow-" + "extra"\nsubparsers.add_parser(name)\n',
            'def register(command):\n'
            '    review = command("shadow-" + "extra")\n'
            '    review.add_argument("--flag")\n',
            'def register(command):\n'
            '    @command("shadow-" + "extra")\n'
            '    def handler():\n'
            '        pass\n',
        ):
            with self.subTest(snippet=snippet):
                source.write_text(snippet)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertNotIn(rel, report["unscanned"])
                self.assertEqual(
                    {item["marker"]: item["files"] for item in report["unregistered"]},
                    {"shadow-extra": [rel]},
                )

    def test_subparsers_saved_on_attributes_are_tracked_or_marked_unresolved(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)

        source.write_text(
            'def register(command):\n'
            '    review = command("shadow-review")\n'
            '    self.scopes = review.add_subparsers(required=True, dest="scope")\n'
            '    self.scopes.add_parser("egm", allow_abbrev=False)\n'
            '    self.scopes.add_parser("extra", allow_abbrev=False)\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertNotIn(rel, report["unscanned"])
        self.assertNotIn(_ident("shadow-review-egm"), report["missing"])
        self.assertIn(_ident("shadow-review-acceptance"), report["missing"])
        self.assertIn(_ident("shadow-review-math"), report["missing"])
        self.assertEqual(
            {item["marker"]: item["files"] for item in report["unregistered"]},
            {"shadow-review extra": [rel]},
        )

        for snippet in (
            'def register(command):\n'
            '    get_holder().scopes = command("shadow-review").add_subparsers(required=True, dest="scope")\n'
            '    get_holder().scopes.add_parser("egm", allow_abbrev=False)\n',
            'def register(command, holders):\n'
            '    holders[0] = command("shadow-review").add_subparsers(required=True, dest="scope")\n'
            '    holders[0].add_parser("egm", allow_abbrev=False)\n',
            'def register(command):\n'
            '    command("shadow-review").add_subparsers(required=True, dest="scope")\n',
            'def register(command):\n'
            '    register_all({"scopes": command("shadow-review").add_subparsers(required=True, dest="scope")})\n',
        ):
            with self.subTest(untracked=snippet):
                source.write_text(snippet)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                self.assertEqual(report["unregistered"], [])
                for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
                    self.assertNotIn(_ident(experiment_id), report["missing"])

    def test_escaped_shadow_registration_is_unscanned(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for registration, invocation, domain in (
            (
                'def register(review):\n'
                '    review.add_argument("domain", choices=("acceptance", "egm", "extra"))\n',
                'register(review)\n',
                'extra',
            ),
            (
                'def register(scopes):\n'
                '    scopes.add_parser("extra")\n',
                'scopes = review.add_subparsers(dest="domain")\n'
                'register([None, scopes][1])\n',
                'extra',
            ),
            (
                'def delegate():\n    yield review\n',
                'next(delegate()).add_argument("domain", choices=("extra",))\n',
                'extra',
            ),
            (
                'def delegate():\n    yield from [review]\n',
                'next(delegate()).add_argument("domain", choices=("extra",))\n',
                'extra',
            ),
            (
                'class Registrar:\n'
                '    def register(self, review):\n'
                '        self.scopes = review.add_subparsers(dest="domain")\n'
                '        self.add_domains()\n'
                '    def add_domains(self):\n'
                '        self.scopes.add_parser("extra")\n',
                'Registrar().register(review)\n',
                'extra',
            ),
            (
                'class Registrar:\n'
                '    def add_domains(self):\n'
                '        self.scopes.add_parser("extra")\n',
                'registrar = Registrar()\n'
                'registrar.scopes = review.add_subparsers(dest="domain")\n'
                'registrar.add_domains()\n',
                'extra',
            ),
            (
                'class Registrar:\n'
                '    def __init__(self, subparsers):\n'
                '        review = subparsers.add_parser("shadow-nested")\n'
                '        self.scopes = review.add_subparsers(dest="domain")\n'
                '    def add_domains(self):\n'
                '        self.scopes.add_parser("extra")\n',
                'registrar = Registrar(subparsers)\nregistrar.add_domains()\n',
                'extra',
            ),
            (
                'def mutate(domains):\n    domains.append("extra")\n',
                'domains = ["acceptance"]\n'
                'review.add_argument("domain", choices=domains)\n'
                'mutate(domains)\n',
                'extra',
            ),
            (
                '',
                'action = review.add_argument("domain", choices=["acceptance"])\n'
                'action.choices.append("extra")\n',
                'extra',
            ),
        ):
            with self.subTest(invocation=invocation):
                source.write_text(
                    'import argparse\nparser = argparse.ArgumentParser()\n'
                    'subparsers = parser.add_subparsers()\n'
                    'review = subparsers.add_parser("shadow-review")\n'
                    + registration + invocation
                )
                parser = runpy.run_path(str(source))["parser"]
                command = "shadow-nested" if "shadow-nested" in registration else "shadow-review"
                self.assertEqual(parser.parse_args([command, domain]).domain, domain)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                for domain in ("acceptance", "egm", "math"):
                    self.assertNotIn(_ident(f"shadow-review-{domain}"), report["missing"])

    def test_conditional_choice_bindings_do_not_select_the_last_branch(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for choices in (
            '''if enabled:
                   domains = ("extra",)
               else:
                   domains = ("acceptance",)
            ''',
            '''domains = ("acceptance",)
               if enabled:
                   domains = ("extra",)
            ''',
            '''
               match enabled:
                   case True:
                       domains = ("extra",)
                   case False:
                       domains = ("acceptance",)
            ''',
            '''domains = ("extra",) if enabled else ("acceptance",)
            ''',
            '''domains = ("acceptance",)
               enabled and (domains := ("extra",))
            ''',
            '''domains = ("extra",)
               for _ in range(1):
                   if enabled:
                       break
               else:
                   domains = ("acceptance",)
            ''',
        ):
            with self.subTest(choices=choices):
                source.write_text(
                    'import argparse\n'
                    'def make_parser(enabled):\n'
                    '    parser = argparse.ArgumentParser()\n'
                    '    review = parser.add_subparsers().add_parser("shadow-review")\n'
                    + textwrap.indent(cleandoc(choices), "    ")
                    + '\n    review.add_argument("domain", choices=domains)\n    return parser\n'
                )
                make_parser = runpy.run_path(str(source))["make_parser"]
                for enabled, domain in ((True, "extra"), (False, "acceptance")):
                    self.assertEqual(make_parser(enabled).parse_args(["shadow-review", domain]).domain, domain)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertTrue(
                    rel in report["unscanned"]
                    or {"marker": "shadow-review extra", "files": [rel]} in report["unregistered"]
                )

    def test_shadow_choices_written_on_other_loop_and_exception_paths(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for body in (
            '''
            domains = ("acceptance",)
            for register_now in (False, True):
                if register_now:
                    review.add_argument("domain", choices=domains)
                domains = ("extra",)
            ''',
            '''
            domains = ("extra",)
            def register(fail):
                nonlocal domains
                try:
                    if fail:
                        raise RuntimeError
                    domains = ("acceptance",)
                finally:
                    review.add_argument("domain", choices=domains)
            try:
                register(True)
            except RuntimeError:
                pass
            ''',
        ):
            with self.subTest(body=body):
                source.write_text(
                    'import argparse\n'
                    'def make_parser():\n'
                    '    parser = argparse.ArgumentParser()\n'
                    '    review = parser.add_subparsers().add_parser("shadow-review")\n'
                    + textwrap.indent(cleandoc(body), "    ")
                    + '\n    return parser\n'
                )
                parser = runpy.run_path(str(source))["make_parser"]()
                self.assertEqual(parser.parse_args(["shadow-review", "extra"]).domain, "extra")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertTrue(
                    rel in report["unscanned"]
                    or {"marker": "shadow-review extra", "files": [rel]} in report["unregistered"]
                )

    def test_lexical_bindings_do_not_borrow_shadowed_choices(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for registration in (
            """def register(cfg):
                   parser.add_subparsers().add_parser("shadow-review").add_argument(
                       "domain", choices=cfg.domains)
               register(SimpleNamespace(domains=("extra",)))
            """,
            """def register():
                   parser.add_subparsers().add_parser("shadow-review").add_argument(
                       "domain", choices=cfg.domains)
                   cfg = None
               try:
                   register()
               except UnboundLocalError:
                   pass
            """,
            """def register():
                   [(parser.add_subparsers().add_parser("shadow-review").add_argument(
                       "domain", choices=scope)) for scope in [("extra",)]]
               register()
            """,
            """def register():
                   (lambda scope: parser.add_subparsers().add_parser("shadow-review").add_argument(
                       "domain", choices=scope))(("extra",))
               register()
            """,
            """def register():
                   match ("extra",):
                       case scope:
                           parser.add_subparsers().add_parser("shadow-review").add_argument(
                               "domain", choices=scope)
               register()
            """,
            """def outer():
                   cfg = SimpleNamespace(domains=("acceptance",))
                   def register():
                       global cfg
                       parser.add_subparsers().add_parser("shadow-review").add_argument(
                           "domain", choices=cfg.domains)
                   register()
               cfg.domains = ("extra",)
               outer()
            """,
        ):
            with self.subTest(registration=registration):
                source.write_text(
                    'import argparse\nfrom types import SimpleNamespace\n'
                    'cfg = SimpleNamespace()\ncfg.domains = ("acceptance",)\n'
                    'scope = ("acceptance",)\nparser = argparse.ArgumentParser()\n'
                    + cleandoc(registration) + "\n"
                )
                parser = runpy.run_path(str(source))["parser"]
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    parser.parse_args(["shadow-review", "acceptance"])
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertTrue(
                    rel in report["unscanned"] or _ident("shadow-review-acceptance") in report["missing"]
                )

        source.write_text(textwrap.dedent('''
            import argparse
            from types import SimpleNamespace
            cfg = SimpleNamespace()
            cfg.domains = ("acceptance",)
            parser = argparse.ArgumentParser()
            def use_local_cfg():
                cfg = None
            def register():
                parser.add_subparsers().add_parser("shadow-review").add_argument(
                    "domain", choices=cfg.domains)
            use_local_cfg()
            register()
        '''))
        parser = runpy.run_path(str(source))["parser"]
        self.assertEqual(parser.parse_args(["shadow-review", "acceptance"]).domain, "acceptance")
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertNotIn(rel, report["unscanned"])
        self.assertNotIn(_ident("shadow-review-acceptance"), report["missing"])

    def test_shadow_registration_in_definition_time_expressions(self):
        source = self.root / "arguments.py"
        for declaration in (
            '@decorate(subparsers.add_parser(name))\nclass Example:\n    pass\n',
            'class Example(base(subparsers.add_parser(name))):\n    pass\n',
            'class Example(metaclass=meta(subparsers.add_parser(name))):\n    pass\n',
            'def register(parser=subparsers.add_parser(name)):\n    pass\n',
            'async def register(*, parser=subparsers.add_parser(name)):\n    pass\n',
            'register = lambda parser=subparsers.add_parser(name): None\n',
        ):
            with self.subTest(declaration=declaration):
                source.write_text(
                    'import argparse\nparser = argparse.ArgumentParser()\n'
                    'subparsers = parser.add_subparsers(dest="name")\n'
                    'name = "shadow-" + "extra"\n'
                    'def decorate(parser):\n    return lambda cls: cls\n'
                    'def base(parser):\n    return object\n'
                    'def meta(parser):\n    return type\n'
                    + declaration
                )
                parser = runpy.run_path(str(source))["parser"]
                self.assertEqual(parser.parse_args(["shadow-extra"]).name, "shadow-extra")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertTrue(
                    "arguments.py" in report["unscanned"]
                    or {"marker": "shadow-extra", "files": ["arguments.py"]} in report["unregistered"]
                )

    def test_sparse_sources_and_marker_paths_are_distinct_from_deletions(self):
        observer = "runner-observer-mcp/events.py"
        finder = "runner/src/omb_runner/review_shadow.py"
        config = "runner/src/omb_runner/config.py"
        source_files = {
            observer: 'class ShadowEvaluator: pass\nclass ShadowStore: pass\n',
            finder: 'VERSION = "mix/ppr-cited-s-0.5@1"\n',
            config: 'flag = "OMB_FINDER_SHADOW"\n',
        }
        for path, contents in source_files.items():
            source = self.root / path
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(contents)
        subprocess.run(["git", "-C", str(self.root), "add", *source_files], check=True)
        for omitted in (finder, config):
            with self.subTest(omitted=omitted):
                subprocess.run(
                    ["git", "-C", str(self.root), "update-index", "--skip-worktree", observer, omitted],
                    check=True,
                )
                for path in (observer, omitted):
                    (self.root / path).unlink()
                sparse_report = inventory(self.reg, self.root, project="agent_machinery")
                subprocess.run(
                    ["git", "-C", str(self.root), "update-index", "--no-skip-worktree", observer, omitted],
                    check=True,
                )
                deleted_report = inventory(self.reg, self.root, project="agent_machinery")
                for path in (observer, omitted):
                    (self.root / path).write_text(source_files[path])
                self.assertEqual(set(sparse_report["unscanned"]), {observer, omitted})
                self.assertNotIn(_ident("observer-shadow"), sparse_report["missing"])
                self.assertNotIn(_ident("finder-ranking"), sparse_report["missing"])
                self.assertEqual(deleted_report["unscanned"], [])
                self.assertIn(_ident("observer-shadow"), deleted_report["missing"])
                self.assertIn(_ident("finder-ranking"), deleted_report["missing"])

    def test_planned_definitions_are_excluded_from_local_inventory(self):
        obj = read_json(DATA / "registry.json")
        planned = next(row for row in obj["entries"] if row["category"] == "planned")
        local = {**planned, "id": "local-experiment", "category": "named", "track": "candidate", "origin": "main"}
        registry = Registry(parse_registry({**obj, "entries": [planned, local]}), {})
        report = inventory(registry, self.root)
        self.assertEqual(report["missing"], [_ident("local-experiment", project=local["project"])])
        self.assertEqual(report["pending_source"], [])
        self.assertEqual(report["unscanned"], [])

    def test_version_annotations_and_final_overwritten_values(self):
        source = self.root / "runner/src/omb_runner/review_shadow.py"
        source.parent.mkdir(parents=True)
        config = source.with_name("config.py")
        config.write_text('flag = "OMB_FINDER_SHADOW"\n')
        finder_id = _ident("finder-ranking")

        for body, expected_changed in (
            ('VERSION: str = "mix/ppr-cited-s-0.5@1"\n', False),
            ('VERSION = "old"\nVERSION: str = "mix/ppr-cited-s-0.5@1"\n', False),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nVERSION: str\n', False),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\ndef f():\n    VERSION = "v2"\n', False),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nclass C:\n    VERSION = "v2"\n', False),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nVERSION = "v2"\n', True),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nVERSION: str = "v2"\n', True),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nVERSION = compute()\n', True),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nVERSION += "-rc1"\n', True),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\ndel VERSION\n', True),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nVERSION, _ = ("v2", 1)\n', True),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nif True:\n    VERSION = "v2"\n', True),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nfrom other import VERSION\n', True),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\ndef VERSION():\n    pass\n', True),
            ('VERSION = "mix/ppr-cited-s-0.5@1"\nx = (VERSION := "v2")\n', True),
        ):
            with self.subTest(body=body):
                source.write_text(body)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertEqual(finder_id in report["version_changed"], expected_changed)
                self.assertNotIn(finder_id, report["missing"])

    def test_version_writes_in_headers_targets_and_other_scopes(self):
        source = self.root / "runner/src/omb_runner/review_shadow.py"
        source.parent.mkdir(parents=True)
        source.with_name("config.py").write_text('flag = "OMB_FINDER_SHADOW"\n')
        expected = "mix/ppr-cited-s-0.5@1"
        for body, changed in (
            ('_ = [(VERSION := "v2") for _ in (1,)]', True),
            ('def f(arg=(VERSION := "v2")):\n    pass', True),
            ('f = lambda arg=(VERSION := "v2"): arg', True),
            ('def wrap(value):\n    return lambda fn: fn\n@wrap(VERSION := "v2")\ndef f():\n    pass', True),
            ('class C((VERSION := "v2") and object):\n    pass', True),
            ('class C(metaclass=(VERSION := "v2") and type):\n    pass', True),
            ('d = {}\nd[(VERSION := "v2")] = 1', True),
            ('d = {}\nd[(VERSION := "v2")]: int = 1', True),
            ('def f():\n    global VERSION\n    VERSION = "v2"\nf()', True),
            ('class C:\n    global VERSION\n    VERSION = "v2"', True),
            (f'class C:\n    global VERSION\n    VERSION = "v2"\nVERSION = {expected!r}', False),
            ('def f():\n    VERSION = "local"\n    def g():\n        nonlocal VERSION\n'
             '        VERSION = "v2"\n    g()\nf()', False),
            ('_ = [VERSION for VERSION in ("v2",)]', False),
        ):
            with self.subTest(body=body):
                source.write_text(f'VERSION = {expected!r}\n{body}\n')
                namespace = runpy.run_path(str(source))
                self.assertEqual(namespace["VERSION"] != expected, changed)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertEqual(_ident("finder-ranking") in report["version_changed"], changed)

    def test_non_regular_and_inaccessible_unlisted_registered_paths_are_unscanned(self):
        replay = self.root / "runner/validation/2026-12-18-finder-scope/replay_shadow.py"
        replay.parent.mkdir(parents=True)
        replay.symlink_to(self.root / "does-not-exist.py")

        finder = self.root / "runner/src/omb_runner/review_shadow.py"
        finder.parent.mkdir(parents=True)
        finder.write_text('VERSION = "mix/ppr-cited-s-0.5@1"\n')
        config = finder.with_name("config.py")
        target = self.root / "real_config.py"
        target.write_text('flag = "OMB_FINDER_SHADOW"\n')
        config.symlink_to(target)
        (self.root / ".gitignore").write_text("runner/src/omb_runner/config.py\n")

        replay_rel = "runner/validation/2026-12-18-finder-scope/replay_shadow.py"
        config_rel = "runner/src/omb_runner/config.py"
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(replay_rel, report["unscanned"])
        self.assertIn(config_rel, report["unscanned"])
        self.assertNotIn(_ident("finder-replay"), report["pending_source"])
        self.assertNotIn(_ident("finder-replay"), report["missing"])
        self.assertNotIn(_ident("finder-ranking"), report["missing"])
        self.assertNotIn(_ident("review-capture"), report["missing"])

        config.unlink()
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertNotIn(config_rel, report["unscanned"])
        self.assertIn(_ident("finder-ranking"), report["missing"])

        os.mkfifo(config)
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(config_rel, report["unscanned"])
        self.assertNotIn(_ident("finder-ranking"), report["missing"])

        config.unlink()
        real_dir = self.root / "real_omb_runner"
        real_dir.mkdir()
        (real_dir / "config.py").write_text('flag = "OMB_FINDER_SHADOW"\n')
        finder.unlink()
        finder.parent.rmdir()
        finder.parent.symlink_to(real_dir)
        (self.root / ".gitignore").write_text("runner/src/omb_runner\n")
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(config_rel, report["unscanned"])
        self.assertIn("runner/src/omb_runner/review_shadow.py", report["unscanned"])
        self.assertNotIn(_ident("finder-ranking"), report["missing"])
        self.assertNotIn(_ident("finder-ranking"), report["pending_source"])

    def test_conditional_and_dynamic_shadow_command_names_are_unscanned(self):
        rel = "arguments.py"
        source = self.root / rel
        for body in (
            'if enabled:\n    name = "shadow-extra"\nelse:\n    name = "other"\nsub.add_parser(name)\n',
            'if enabled:\n    name = "shadow-a"\nelse:\n    name = "shadow-b"\nsub.add_parser(name)\n',
            'sub.add_parser("shadow-extra" if enabled else "other")\n',
            'sub.add_parser((enabled and "shadow-extra") or "other")\n',
            'name = "shadow-"\nname += suffix\nsub.add_parser(name)\n',
            'try:\n    name = "shadow-extra"\nexcept RuntimeError:\n    name = "other"\nsub.add_parser(name)\n',
            'sub.add_parser(f"shadow-{suffix}")\n',
            'prefix = "shadow"\nsub.add_parser(f"{prefix}-{suffix}")\n',
            'sub.add_parser(f"shadow-{suffix!r}")\n',
            'sub.add_parser(f"shadow-{suffix:s}")\n',
            'sub.add_parser("shadow-" + suffix)\n',
            'sub.add_parser("shadow-%s" % suffix)\n',
            'sub.add_parser("shadow-{}".format(suffix))\n',
            'sub.add_parser("report", aliases=[f"shadow-{suffix}"])\n',
            'sub.add_parser("report", aliases=["shadow-" + suffix])\n',
        ):
            with self.subTest(body=body):
                source.write_text(
                    'import argparse\n'
                    'def make_parser(enabled=True, suffix="extra"):\n'
                    '    parser = argparse.ArgumentParser()\n'
                    '    sub = parser.add_subparsers(dest="cmd")\n'
                    + textwrap.indent(body, "    ")
                    + '    return parser\n'
                )
                parser = runpy.run_path(str(source))["make_parser"]()
                expected = "shadow-a" if '"shadow-a"' in body else ("shadow-'extra'" if "!r" in body else "shadow-extra")
                self.assertEqual(parser.parse_args([expected]).cmd, expected)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])

        # Simple static f-strings resolve cleanly without false unscanned gaps.
        source.write_text(
            'import argparse\n'
            'kind = "extra"\n'
            'parser = argparse.ArgumentParser()\n'
            'sub = parser.add_subparsers(dest="cmd")\n'
            'sub.add_parser(f"shadow-{kind}")\n'
            'msg = f"shadow-{unknown}"\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertEqual(report["unscanned"], [])
        self.assertEqual(
            {item["marker"]: item["files"] for item in report["unregistered"]},
            {"shadow-extra": [rel]},
        )

        # Non-shadow conditional command names do not mark the file unscanned.
        source.write_text(
            'import argparse\n'
            'def make_parser(enabled):\n'
            '    parser = argparse.ArgumentParser()\n'
            '    sub = parser.add_subparsers(dest="cmd")\n'
            '    if enabled:\n'
            '        name = "alpha"\n'
            '    else:\n'
            '        name = "beta"\n'
            '    sub.add_parser(name)\n'
            '    return parser\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertEqual(report["unscanned"], [])
        self.assertEqual(report["unregistered"], [])

        # Static f-string expansion still obeys MAX_STATIC_CHARS.
        source.write_text('S = "a"\n' + 'S = f"{S}{S}"\n' * 20)
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertIn(rel, report["unscanned"])

    def test_inherited_argparse_parents_and_varargs_mark_shadow_unscanned(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for decl in (
            'review = sub.add_parser("shadow-review", parents=[base])\n',
            'review = command("shadow-review", parents=[base])\n',
            'review = sub.add_parser("shadow-review")\n'
            'scopes = review.add_subparsers(dest="scope")\n'
            'scopes.add_parser("extra", parents=[base])\n',
            'review = sub.add_parser("shadow-review", parents=[])\n',
        ):
            with self.subTest(decl=decl):
                source.write_text(
                    'import argparse\n'
                    'base = argparse.ArgumentParser(add_help=False)\n'
                    'base.add_argument("domain", choices=("acceptance", "egm", "math", "extra"))\n'
                    'parser = argparse.ArgumentParser()\n'
                    'sub = parser.add_subparsers()\n'
                    'def command(name, **kw):\n'
                    '    return sub.add_parser(name, **kw)\n'
                    + decl
                )
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
                    self.assertNotIn(_ident(experiment_id), report["missing"])

        # Immutable empty parents=() and non-shadow parents=[base] stay clean.
        source.write_text(
            'import argparse\n'
            'base = argparse.ArgumentParser(add_help=False)\n'
            'parser = argparse.ArgumentParser()\n'
            'sub = parser.add_subparsers()\n'
            'review = sub.add_parser("shadow-review", parents=())\n'
            'review.add_argument("domain", choices=("acceptance", "egm", "math"))\n'
            'sub.add_parser("export", parents=[base])\n'
        )
        report = inventory(self.reg, self.root, project="agent_machinery")
        self.assertEqual(report["unscanned"], [])
        for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
            self.assertNotIn(_ident(experiment_id), report["missing"])
        self.assertEqual(report["unregistered"], [])

    def test_add_argument_dest_and_kwargs_handling(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)

        # Valid dest="domain" declarations (with and without positional arg).
        for call, argv in (
            ('review.add_argument(dest="domain", choices=("extra",))', ["shadow-review", "extra"]),
            ('review.add_argument("--target", dest="domain", choices=("extra",))', ["shadow-review", "--target", "extra"]),
            ('DEST = "domain"\nreview.add_argument(dest=DEST, choices=("extra",))', ["shadow-review", "extra"]),
        ):
            with self.subTest(call=call):
                source.write_text(
                    'import argparse\nparser = argparse.ArgumentParser()\n'
                    'review = parser.add_subparsers().add_parser("shadow-review")\n'
                    + call + '\n'
                )
                parser = runpy.run_path(str(source))["parser"]
                self.assertEqual(parser.parse_args(argv).domain, "extra")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertEqual(report["unscanned"], [])
                self.assertEqual(
                    {item["marker"]: item["files"] for item in report["unregistered"]},
                    {"shadow-review": [rel], "shadow-review extra": [rel]},
                )
                self.assertIn(_ident("shadow-review-acceptance"), report["missing"])

        # Dynamic dest, **kwargs, and *args mark the file unscanned.
        for call, argv in (
            ('review.add_argument(dest=dest_name, choices=("extra",))', ["shadow-review", "extra"]),
            ('review.add_argument("--target", dest=dest_name, choices=("extra",))', ["shadow-review", "--target", "extra"]),
            ('review.add_argument(**{"dest": "domain", "choices": ("extra",)})', ["shadow-review", "extra"]),
            ('review.add_argument("domain", **extra_kwargs)', ["shadow-review", "extra"]),
            ('review.add_argument(*extra_args, choices=("extra",))', ["shadow-review", "extra"]),
        ):
            with self.subTest(unresolved_call=call):
                source.write_text(
                    'import argparse\n'
                    'def make_parser(dest_name="domain", extra_args=("domain",), extra_kwargs=None):\n'
                    '    extra_kwargs = extra_kwargs or {"choices": ("extra",)}\n'
                    '    parser = argparse.ArgumentParser()\n'
                    '    review = parser.add_subparsers().add_parser("shadow-review")\n'
                    + f'    {call}\n'
                    '    return parser\n'
                )
                parser = runpy.run_path(str(source))["make_parser"]()
                self.assertEqual(parser.parse_args(argv).domain, "extra")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                self.assertEqual(report["unregistered"], [])

    def test_add_argument_implied_domain_dest_and_dynamic_option_names(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        prefix = (
            'import argparse\n'
            'parser = argparse.ArgumentParser()\n'
            'review = parser.add_subparsers().add_parser("shadow-review")\n'
        )
        for call, argv, field, value, unregistered in (
            (
                'review.add_argument("--domain", choices=("math", "extra"))',
                ["shadow-review", "--domain", "math"],
                "domain",
                "math",
                {"shadow-review extra"},
            ),
            (
                'review.add_argument("-d", "--domain", choices=("extra",))',
                ["shadow-review", "-d", "extra"],
                "domain",
                "extra",
                {"shadow-review", "shadow-review extra"},
            ),
            (
                'review.add_argument("--domain-name", choices=("extra",))',
                ["shadow-review", "--domain-name", "extra"],
                "domain_name",
                "extra",
                {"shadow-review"},
            ),
        ):
            with self.subTest(call=call):
                source.write_text(prefix + call + '\n')
                parser = runpy.run_path(str(source))["parser"]
                parsed = parser.parse_args(argv)
                self.assertEqual(getattr(parsed, field), value)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertEqual(report["unscanned"], [])
                self.assertEqual(
                    {item["marker"] for item in report["unregistered"]},
                    unregistered,
                )
                if field != "domain":
                    for experiment_id in ("shadow-review-acceptance", "shadow-review-egm",
                                          "shadow-review-math"):
                        self.assertIn(_ident(experiment_id), report["missing"])
                    continue
                self.assertIn(_ident("shadow-review-acceptance"), report["missing"])
                self.assertIn(_ident("shadow-review-egm"), report["missing"])
                if value == "math":
                    self.assertNotIn(_ident("shadow-review-math"), report["missing"])
                else:
                    self.assertIn(_ident("shadow-review-math"), report["missing"])

        for snippet, suffix, argv, field in (
            (
                'review.add_argument("-d", "--" + suffix, choices=("extra",))',
                "domain",
                ["shadow-review", "-d", "extra"],
                "domain",
            ),
            (
                'review.add_argument("--domain", "--" + suffix, choices=("extra",))',
                "other",
                ["shadow-review", "--domain", "extra"],
                "domain",
            ),
        ):
            with self.subTest(dynamic_option=snippet):
                source.write_text(
                    'import argparse\n'
                    'def make_parser(suffix=' + repr(suffix) + '):\n'
                    '    parser = argparse.ArgumentParser()\n'
                    '    review = parser.add_subparsers().add_parser("shadow-review")\n'
                    f'    {snippet}\n'
                    '    return parser\n'
                )
                parser = runpy.run_path(str(source))["make_parser"]()
                self.assertEqual(getattr(parser.parse_args(argv), field), "extra")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                self.assertEqual(report["unregistered"], [])

    def test_computed_shadow_options_are_observed_and_dynamic_ones_unscanned(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for body, argv, expected in (
            (
                'import argparse\n'
                'parser = argparse.ArgumentParser()\n'
                'parser.add_argument("--shadow-" + "extra")\n',
                ["--shadow-extra", "value"],
                {"--shadow-extra"},
            ),
            (
                'import argparse\n'
                'kind = "extra"\n'
                'parser = argparse.ArgumentParser()\n'
                'parser.add_argument(f"--shadow-{kind}")\n',
                ["--shadow-extra", "value"],
                {"--shadow-extra"},
            ),
            (
                'import argparse\n'
                'OPTION = "--shadow-" + "extra"\n'
                'parser = argparse.ArgumentParser()\n'
                'parser.add_argument(OPTION)\n',
                ["--shadow-extra", "value"],
                {"--shadow-extra"},
            ),
            (
                'import argparse\n'
                'parser = argparse.ArgumentParser()\n'
                'review = parser.add_subparsers().add_parser("shadow-review")\n'
                'review.add_argument("--shadow-" + "extra")\n',
                ["shadow-review", "--shadow-extra", "value"],
                {"--shadow-extra", "shadow-review"},
            ),
        ):
            with self.subTest(body=body):
                source.write_text(body)
                parser = runpy.run_path(str(source))["parser"]
                self.assertEqual(parser.parse_args(argv).shadow_extra, "value")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertEqual(report["unscanned"], [])
                self.assertEqual(
                    {item["marker"] for item in report["unregistered"]},
                    expected,
                )

        for body in (
            'import argparse\n'
            'def make_parser(suffix="extra"):\n'
            '    parser = argparse.ArgumentParser()\n'
            '    parser.add_argument("--shadow-" + suffix)\n'
            '    return parser\n',
            'import argparse\n'
            'def make_parser(suffix="extra"):\n'
            '    parser = argparse.ArgumentParser()\n'
            '    review = parser.add_subparsers().add_parser("shadow-review")\n'
            '    review.add_argument("--shadow-" + suffix)\n'
            '    return parser\n',
        ):
            with self.subTest(dynamic=body):
                source.write_text(body)
                parser = runpy.run_path(str(source))["make_parser"]()
                argv = ["--shadow-extra", "value"]
                if "review" in body:
                    argv = ["shadow-review", *argv]
                self.assertEqual(parser.parse_args(argv).shadow_extra, "value")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                self.assertEqual(report["unregistered"], [])

    def test_argument_metadata_does_not_imply_shadow_subcommands(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for body, unregistered in (
            (
                'import argparse\n'
                'parser = argparse.ArgumentParser()\n'
                'sub = parser.add_subparsers()\n'
                'sub.add_parser("shadow-review", help="shadow-review math")\n',
                {"shadow-review"},
            ),
            (
                'import argparse\n'
                'parser = argparse.ArgumentParser(description="shadow-review math")\n'
                'sub = parser.add_subparsers()\n'
                'sub.add_parser("shadow-review")\n',
                {"shadow-review"},
            ),
            (
                'import argparse\n'
                'parser = argparse.ArgumentParser()\n'
                'sub = parser.add_subparsers()\n'
                'review = sub.add_parser("shadow-review")\n'
                'review.add_argument("domain", choices=("acceptance", "egm"),\n'
                '                    help="shadow-review math")\n'
                'review.add_argument("--output", metavar="shadow-review math")\n',
                set(),
            ),
            (
                'import argparse\n'
                'parser = argparse.ArgumentParser()\n'
                'sub = parser.add_subparsers()\n'
                'HELP = "shadow-review math"\n'
                'sub.add_parser("shadow-review", help=HELP)\n',
                {"shadow-review"},
            ),
        ):
            with self.subTest(body=body):
                source.write_text(body)
                parser = runpy.run_path(str(source))["parser"]
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    parser.parse_args(["shadow-review", "math"])
                self.assertEqual(error.exception.code, 2)
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(_ident("shadow-review-math"), report["missing"])
                self.assertEqual(
                    {item["marker"] for item in report["unregistered"]},
                    unregistered,
                )

    def test_domain_action_attribute_writes_invalidate_choices(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for decl, mutation in (
            ('action = review.add_argument("domain", choices=("acceptance",))', 'action.choices = ("extra",)'),
            ('action = review.add_argument("domain", choices=["acceptance"])', 'action.choices += ["extra"]'),
            ('action = review.add_argument("domain", choices=("acceptance",))', 'del action.choices'),
            ('action = review.add_argument("domain", choices=["acceptance"])', 'action.choices[0] = "extra"'),
            ('action = review.add_argument(dest="domain", choices=("acceptance",))', 'action.choices = ("extra",)'),
            ('action = review.add_argument("domain", choices=("acceptance",))', 'def mutate():\n    action.choices = ("extra",)\nmutate()'),
        ):
            with self.subTest(mutation=mutation):
                source.write_text(
                    'import argparse\nparser = argparse.ArgumentParser()\n'
                    'review = parser.add_subparsers().add_parser("shadow-review")\n'
                    + decl + '\n' + mutation + '\n'
                )
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
                    self.assertNotIn(_ident(experiment_id), report["missing"])

    def test_mutable_set_and_derived_container_dependencies_are_unscanned(self):
        rel = "model-selector/src/model_selector/ops/domains/arguments.py"
        source = self.root / rel
        source.parent.mkdir(parents=True)
        for body in (
            'S = {"acceptance"}\nreview.add_argument("domain", choices=S)\nS.add("extra")\n',
            'S = {"acceptance"}\nT = S | {"egm"}\nreview.add_argument("domain", choices=T)\nS.add("extra")\n',
            'S = {"acceptance"}\nT = S\nreview.add_argument("domain", choices=S)\nT.add("extra")\n',
            'S = {"acceptance"}\nreview.add_argument("domain", choices=S)\nS |= {"extra"}\n',
            'S = {"acceptance", "math"}\nT = S - {"math"}\nreview.add_argument("domain", choices=T)\nS.add("extra")\n',
            'S = {"acceptance", "egm"}\nT = S & {"acceptance", "extra"}\nreview.add_argument("domain", choices=T)\nS.add("extra")\n',
            'S = {"acceptance"}\nT = S ^ {"egm"}\nreview.add_argument("domain", choices=T)\nS.add("extra")\n',
            'S = {"acceptance"}\ndef mutate(x):\n    x.add("extra")\nreview.add_argument("domain", choices=S)\nmutate(S)\n',
            'BASE = ["acceptance"]\nCOPY = (*BASE, "egm")\ndef register():\n    review.add_argument("domain", choices=COPY)\ndef mutate():\n    BASE.append("extra")\nregister()\nmutate()\n',
            'BASE = ["acceptance"]\nCOPY = BASE + ["egm"]\ndef mutate():\n    BASE.append("extra")\ndef register():\n    review.add_argument("domain", choices=COPY)\nmutate()\nregister()\n',
            'BASE = ["acceptance"]\nB = [*BASE]\nC = B + ["egm"]\nD = (*C,)\ndef register():\n    review.add_argument("domain", choices=D)\ndef mutate():\n    BASE.append("extra")\nregister()\nmutate()\n',
            'BASE = {"acceptance"}\nALIAS = BASE\nEXPANDED = {*ALIAS, "egm"}\ndef later():\n    ALIAS.add("extra")\nreview.add_argument("domain", choices=EXPANDED)\nlater()\n',
        ):
            with self.subTest(body=body):
                source.write_text(
                    'import argparse\nparser = argparse.ArgumentParser()\n'
                    'review = parser.add_subparsers().add_parser("shadow-review")\n'
                    + body
                )
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])
                for experiment_id in ("shadow-review-acceptance", "shadow-review-egm", "shadow-review-math"):
                    self.assertNotIn(_ident(experiment_id), report["missing"])

    def test_add_parser_aliases_track_late_container_mutation(self):
        rel = "arguments.py"
        source = self.root / rel
        for body in (
            'ALIASES = ["shadow-audit"]\n'
            'def register():\n    sub.add_parser("shadow-review", aliases=ALIASES)\n'
            'def mutate():\n    ALIASES.append("shadow-extra")\n'
            'mutate()\nregister()\n',
            'ALIASES = ["other"]\n'
            'def register():\n    sub.add_parser("report", aliases=ALIASES)\n'
            'def mutate():\n    ALIASES.append("shadow-extra")\n'
            'mutate()\nregister()\n',
            'ALIASES = {"other"}\n'
            'def register():\n    sub.add_parser("report", aliases=ALIASES)\n'
            'def mutate():\n    ALIASES.add("shadow-extra")\n'
            'mutate()\nregister()\n',
            'BASE = ["other"]\n'
            'def mutate():\n    BASE.append("shadow-extra")\n'
            'def register():\n    ALIASES = [*BASE]\n    sub.add_parser("report", aliases=ALIASES)\n'
            'mutate()\nregister()\n',
        ):
            with self.subTest(body=body):
                source.write_text(
                    'import argparse\nparser = argparse.ArgumentParser()\n'
                    'sub = parser.add_subparsers(dest="command")\n'
                    + body
                )
                parser = runpy.run_path(str(source))["parser"]
                self.assertEqual(parser.parse_args(["shadow-extra"]).command, "shadow-extra")
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])

        # Top-level mutation after add_parser is also conservatively unscanned.
        for body in (
            'ALIASES = ["shadow-audit"]\nsub.add_parser("shadow-review", aliases=ALIASES)\nALIASES.append("shadow-extra")\n',
            'ALIASES = ["other"]\nsub.add_parser("report", aliases=ALIASES)\nALIASES.append("shadow-extra")\n',
            'ALIASES = {"other"}\nsub.add_parser("report", aliases=ALIASES)\nALIASES.add("shadow-extra")\n',
            'BASE = ["other"]\nALIASES = [*BASE]\nsub.add_parser("report", aliases=ALIASES)\nBASE.append("shadow-extra")\n',
        ):
            with self.subTest(top_level=body):
                source.write_text(
                    'import argparse\nparser = argparse.ArgumentParser()\n'
                    'sub = parser.add_subparsers(dest="command")\n'
                    + body
                )
                report = inventory(self.reg, self.root, project="agent_machinery")
                self.assertIn(rel, report["unscanned"])


class InventoryCli(unittest.TestCase):
    def test_null_profile_is_rejected_without_disclosing_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "private-profile.json"
            profile.write_text("null", encoding="utf-8")
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = cli.main(["inventory", "--profile", str(profile), "--project", "lagrangian"])
            self.assertEqual(code, 2)
            self.assertIs(json.loads(stderr.getvalue())["execution_authorized"], False)
            self.assertNotIn(profile.name, stderr.getvalue())
