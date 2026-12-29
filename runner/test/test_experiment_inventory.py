import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from omb_runner.experiments import cli
from omb_runner.experiments.inventory import MAX_SOURCE_BYTES, inventory, warning_names
from omb_runner.experiments.registry import Registry, parse_registry, read_json, read_repo_regular_bytes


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
        source.write_text(
            'VERSION = "v2"\nprint("OMB_FINDER_SHADOW")\n'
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

    def test_bounded_fd_source_read_rejects_oversized_fifo_and_symlink_parent(self):
        oversized = self.root / "big.py"
        oversized.write_bytes(b"a = 1\n" + b" " * (MAX_SOURCE_BYTES + 16))
        with self.assertRaises(ValueError):
            read_repo_regular_bytes(self.root, "big.py", MAX_SOURCE_BYTES)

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
