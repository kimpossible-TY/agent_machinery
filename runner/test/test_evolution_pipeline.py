"""Unit and integration tests for Phase 2 friction capture and `omb-runner evolve`."""
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from runner_test_case import IsolatedRunnerTestCase

from omb_runner import evolution, integrations, state_machine, store
from omb_runner.cli import main as runner_main
from omb_runner.config import RunnerConfig


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


class EvolutionPipelineTests(IsolatedRunnerTestCase):
    def _run_cli(self, argv: list[str], *, now_val: int = 2000) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = runner_main(argv, now_fn=lambda: now_val)
        return code, json.loads(buf.getvalue())

    def _seed_done_run(
        self,
        conn,
        state_dir: Path,
        *,
        run_id: str,
        plan_id: str,
        pr_number: int | None = None,
        commands: list[str] | None = None,
        review_findings: list[str] | None = None,
        repo_root: str = "/tmp/demo-repo",
    ) -> None:
        ctx = {
            "deliver_pr": pr_number,
            "verification_plan": {"stage": "merge", "changed_paths": ["runner/src/app.py"]},
        }
        store.create_run(
            conn,
            run_id=run_id,
            plan_id=plan_id,
            task_id=f"task-{run_id}",
            repo_root=repo_root,
            base_sha="a" * 40,
            context=ctx,
            authorized=True,
            now=1000,
        )
        store.commit_step(conn, run_id, next_state="PLAN_VALIDATED", reason="ok", context=ctx, now=1001)
        store.commit_step(conn, run_id, next_state="MODEL_SELECTED", reason="ok", context=ctx, now=1002)
        store.commit_step(conn, run_id, next_state="VERIFYING", reason="ok", context=ctx, now=1003)
        att = None
        if review_findings:
            att = store.AttemptRecord(
                step_name="verify:code-reviewer:synth",
                attempt=1,
                executor="codex",
                profile_id="codex-t3",
                status="ok",
                exit_code=0,
                result_json={"verdict": "fail", "findings": review_findings},
                started_at=1003,
                finished_at=1010,
            )
        store.commit_step(conn, run_id, next_state="GATING", reason="ok", context=ctx, attempt_record=att, now=1010)
        store.commit_step(conn, run_id, next_state="DONE", reason="all_gates_passed", context=ctx, now=1015)

        if commands:
            log_dir = state_dir / "runs" / run_id / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            lines = [
                json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": cmd}})
                for cmd in commands
            ]
            (log_dir / "exec-attempt-1.stdout.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_adhoc_command_normalization_redacts_secrets_paths_and_shas(self):
        cmd1 = (
            "GH_TOKEN=ghp_supersecret1234567890 python3 -c "
            "'import json; print(json.load(open(\"/Users/example/secret/file.json\")))' "
            + "a" * 40
        )
        cmd2 = (
            "GH_TOKEN=ghp_differentsecret9876543 python3 -c "
            "'import json; print(json.load(open(\"/tmp/other/path.json\")))' "
            + "b" * 40
        )
        n1 = evolution.normalize_adhoc_command(cmd1)
        n2 = evolution.normalize_adhoc_command(cmd2)
        self.assertIsNotNone(n1)
        self.assertEqual(n1["category"], "python-inline")
        self.assertEqual(n1["signature_key"], n2["signature_key"])
        self.assertNotIn("ghp_supersecret", n1["skeleton"])
        self.assertNotIn("/Users/example", n1["skeleton"])
        self.assertNotIn("a" * 40, n1["skeleton"])
        # Standard omb-common & unittest commands are ignored
        self.assertIsNone(evolution.normalize_adhoc_command("omb-common json-check --file a.json"))
        self.assertIsNone(evolution.normalize_adhoc_command("python3 -B -m unittest discover -s test -v"))
        self.assertEqual(evolution.sanitize_text("node -e 'JSON.parse(\"private phrase\")' --password unknown"),
                         "json.parse")

    def test_every_generated_plan_matches_planner_contract(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for surface in ("common-tools", "repo-invariant", "model-selector"):
                plan = evolution._build_plan_for_proposal(
                    dict(proposal_id="test", target_surface=surface, signature_key="example", distinct_run_count=3),
                    [], root,
                )
                path = root / "example.json"
                path.write_text(json.dumps(plan))
                code, result, err = integrations.validate_plan(RunnerConfig.from_env(), str(path))
                self.assertEqual(code, 0, (surface, result, err))

    def test_refresh_cannot_overwrite_a_newer_proposal_from_another_connection(self):
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td) / "state"
            db = sdir / "runner.sqlite3"
            cfg = RunnerConfig(state_dir=sdir, db_path=db)
            with closing(store.connect(db)) as reader, closing(store.connect(db)) as writer:
                for n in (1, 2, 3):
                    self._seed_done_run(
                        writer, sdir, run_id=f"r-{n}", plan_id=f"plan-{n}", pr_number=n,
                        commands=["python3 -c 'import json; print(json.load(open(\"a.json\")))'"])
                    if n < 3:
                        evolution.record_run_observations(writer, cfg, f"r-{n}", now=2000)
                # Interleave a real commit immediately before SQLite takes
                # the refreshing connection's write lock.
                writes = []
                def before_lock(sql):
                    if sql.startswith("BEGIN IMMEDIATE") and not writes:
                        evolution.record_run_observations(writer, cfg, "r-3", now=2001)
                        writes.append(evolution._list_proposals(writer)[0]["status"])

                reader.set_trace_callback(before_lock)
                result = evolution.refresh_proposals(reader, now=2001)
                reader.set_trace_callback(None)
                self.assertEqual(writes, ["ready"])
                self.assertEqual((result[0]["status"], result[0]["distinct_run_count"]), ("ready", 3))

    def test_anti_bloat_thresholds_and_mirror_merge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sdir = root / "state"
            db_path = sdir / "runner.sqlite3"
            mirror_sdir = root / "mirror_state"
            mirror_db = mirror_sdir / "runner.sqlite3"
            cfg = RunnerConfig(state_dir=sdir, db_path=db_path)
            mcfg = RunnerConfig(state_dir=mirror_sdir, db_path=mirror_db)

            repeated_cmd = "python3 -c 'import json; d=json.load(open(\"a/b.json\")); print(len(d))'"

            with closing(store.connect(db_path)) as conn:
                # 4 occurrences inside ONE run must stay 'collecting'
                self._seed_done_run(
                    conn, sdir, run_id="r-1", plan_id="plan-1", pr_number=10,
                    commands=[repeated_cmd] * 4,
                    review_findings=["BLOCKER [symlink-safety]: runner/src/a.py:10 missing O_NOFOLLOW"],
                )
                evolution.record_run_observations(conn, cfg, "r-1", now=2000)
                props = evolution.list_proposals(conn)
                by_surface = {p["target_surface"]: p for p in props}
                self.assertEqual(by_surface["common-tools"]["status"], "collecting")
                self.assertEqual(by_surface["repo-invariant"]["status"], "collecting")

                # Second run on same repo promotes repo-invariant (>=2 runs), common-tools still collecting (<3)
                self._seed_done_run(
                    conn, sdir, run_id="r-2", plan_id="plan-2", pr_number=11,
                    commands=[repeated_cmd],
                    review_findings=["BLOCKER [symlink-safety]: runner/src/b.py:22 missing O_NOFOLLOW"],
                )
                evolution.record_run_observations(conn, cfg, "r-2", now=2010)
                props2 = {p["target_surface"]: p for p in evolution.list_proposals(conn)}
                self.assertEqual(props2["repo-invariant"]["status"], "ready")
                self.assertEqual(props2["common-tools"]["status"], "collecting")

            # Third run lives on remote VM mirror DB -> merging mirror promotes common-tools to 'ready'
            with closing(store.connect(mirror_db)) as mconn:
                self._seed_done_run(
                    mconn, mirror_sdir, run_id="r-vm-3", plan_id="plan-3", pr_number=12,
                    commands=[repeated_cmd],
                )
                evolution.record_run_observations(mconn, mcfg, "r-vm-3", now=2020)

            code, out = self._run_cli([
                "--db", str(db_path), "--state-dir", str(sdir),
                "evolve", "status", "--surface", "common-tools", "--mirror-db", str(mirror_db),
            ])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["count"], 1)
            self.assertEqual(out["proposals"][0]["status"], "ready")
            pid = out["proposals"][0]["proposal_id"]
            with closing(store.connect(mirror_db)) as mconn:
                mconn.execute("UPDATE friction_observations SET metadata_json=?",
                              (json.dumps({"skeleton": "private phrase `unsafe`", "extra": "private phrase"}),))
            with closing(store.connect(db_path)) as conn:
                packet = evolution.generate_proposal_packet(conn, cfg, pid, target_repo=root, mirror_db_path=mirror_db)
                self.assertNotIn("private phrase", json.dumps(packet))
                with self.assertRaisesRegex(evolution.EvolutionError, "proposal_not_ready"):
                    evolution.apply_proposal(conn, cfg, pid, target_repo=root, authorize=True)
                self.assertEqual(evolution.list_proposals(conn, surface="common-tools")[0]["status"], "collecting")
            self.assertEqual(out["proposals"][0]["distinct_run_count"], 3)

    def test_evolve_propose_and_apply_isolated_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "machinery"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.test")
            (repo / "README.md").write_text("demo\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "init")
            main_head = _git(repo, "rev-parse", "HEAD")

            sdir = root / "state"
            db_path = sdir / "runner.sqlite3"
            cfg = RunnerConfig(state_dir=sdir, db_path=db_path)
            cmd = "python3 -c 'import json; print(json.load(open(\"x/y.json\")))'"
            with closing(store.connect(db_path)) as conn:
                for i in range(1, 4):
                    self._seed_done_run(
                        conn, sdir, run_id=f"r-{i}", plan_id=f"plan-{i}", pr_number=100 + i,
                        commands=[cmd], repo_root=str(repo),
                    )
                    evolution.record_run_observations(conn, cfg, f"r-{i}", now=3000 + i)
                proposal = evolution.list_proposals(conn, surface="common-tools")[0]
                pid = proposal["proposal_id"]

            # Propose generates packet, markdown, and valid plan.json
            code, packet = self._run_cli([
                "--db", str(db_path), "--state-dir", str(sdir),
                "evolve", "propose", "--proposal-id", pid, "--target-repo", str(repo), "--no-mirror",
            ])
            self.assertEqual(code, 0, packet)
            self.assertTrue(Path(packet["packet_path"]).is_file())
            self.assertTrue(Path(packet["plan_path"]).is_file())
            plan = json.loads(Path(packet["plan_path"]).read_text(encoding="utf-8"))
            self.assertEqual(plan["schema_version"], 1)
            self.assertEqual(len(plan["tasks"]), 1)

            # Apply without --authorize pauses with exit code 11
            code_pause, out_pause = self._run_cli([
                "--db", str(db_path), "--state-dir", str(sdir),
                "evolve", "apply", "--proposal-id", pid, "--target-repo", str(repo), "--no-mirror",
            ])
            self.assertEqual(code_pause, 11, out_pause)
            self.assertEqual(out_pause["status"], "PAUSED_APPROVAL")

            # Exercise the actual start_run contract. Stop before provider selection.
            def fake_drive(conn, config, run_id, **kwargs):
                run = store.load_run(conn, run_id)
                wt = Path(run["repo_root"])
                self.assertTrue(wt.is_dir())
                self.assertNotEqual(wt.resolve(), repo.resolve())
                self.assertTrue(run["authorized"])
                self.assertEqual(run["context"]["evolution_proposal_id"], pid)
                self.assertEqual(run["base_sha"], main_head)
                for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "PAUSED_APPROVAL"):
                    store.commit_step(conn, run_id, next_state=state, reason="test", context=run["context"])
                return {"run_id": run_id, "state": state}

            args = ["--db", str(db_path), "--state-dir", str(sdir), "evolve", "apply", "--proposal-id", pid,
                    "--target-repo", str(repo), "--no-mirror", "--authorize"]
            def refs_and_trees():
                return [subprocess.check_output(["git", "-C", str(repo), *cmd])
                        for cmd in (["branch", "--list"], ["worktree", "list", "--porcelain"])]

            before = refs_and_trees()
            with patch.object(state_machine, "start_run", side_effect=ValueError("registration rejected")) as start:
                self.assertEqual(self._run_cli(args)[0], 2)
                start.assert_called_once()
            self.assertEqual(refs_and_trees(), before)
            with patch.object(state_machine, "drive", side_effect=fake_drive):
                code_ok, out_ok = self._run_cli(args)
                self.assertEqual(code_ok, 11, out_ok)
                work = Path(out_ok["worktree"])
                (work / "uncommitted").write_text("preserve")
                self.assertIn("proposal_already_started", self._run_cli(args)[1]["error"])
                self.assertEqual((work / "uncommitted").read_text(), "preserve")
                with closing(store.connect(db_path)) as conn:
                    run = store.load_run(conn, out_ok["run_id"])
                    for state in ("EXECUTING", "GATING", "DONE"):
                        store.commit_step(conn, run["run_id"], next_state=state, reason="test", context=run["context"])
                    self.assertEqual(evolution.list_proposals(conn)[0]["status"], "delivered")
                self.assertIn("proposal_not_ready", self._run_cli(args)[1]["error"])
            trap = root / "trap"
            trap.write_text("unchanged")
            plan_file = Path(packet["plan_path"])
            plan_file.unlink()
            plan_file.symlink_to(trap)
            self.assertEqual(self._run_cli(args)[0], 2)
            self.assertEqual(trap.read_text(), "unchanged")
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), main_head)
            self.assertEqual(_git(repo, "status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
