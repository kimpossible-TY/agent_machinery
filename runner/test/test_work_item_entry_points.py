from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

for _host_selector_var in (
    "OMB_DEFAULT_CATALOG",
    "OMB_DEFAULT_READINESS",
    "OMB_DEFAULT_SELECTOR_STATE",
    "OMB_MODEL_SELECTOR_ROOT",
):
    os.environ.pop(_host_selector_var, None)
del _host_selector_var

from omb_runner import cli, integrations, state_machine, store
from test_branch_review_and_hardening import _commit_file, _git, _init_git_repo


class WorkItemEntryPointTests(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        _init_git_repo(self.repo)
        self.state = root / "state"
        self.db = self.state / "runner.sqlite3"
        self.plan_file = root / "plan.json"
        self.task = {
            "task_id": "reader", "title": "Reader", "goal": "Open a page", "role": "worker",
            "acceptance": ["Page opens"], "verification": ["true"], "write_paths": [],
            "read_paths": [], "depends_on": [], "resources": [], "required_tools": ["shell"],
        }
        with closing(store.connect(self.db)) as conn:
            store.register_work_item(conn, work_item_id="W1", project_id="studio",
                                     title="Reader", acceptance=["Page opens"])

    def write_plan(self, plan_id):
        self.plan_file.write_text(json.dumps({
            "schema_version": 1, "plan_id": plan_id, "project_root": str(self.repo),
            "goal": "Open a page", "tasks": [self.task],
        }))

    def invoke(self, *args, expected_code=0):
        # Exercise CLI and persistence through INIT without depending on installed tools.
        def repo_status(config, repo_root):
            head = _git(Path(repo_root), "rev-parse", "HEAD").stdout.strip()
            return 0, {"status": "ok", "result": {"head": head}}, ""

        def validate_plan(config, plan_path, *, catalog_path):
            plan = json.loads(Path(plan_path).read_text())
            tasks = [
                {"task_id": task["task_id"],
                 "selector_task_id": integrations.build_selector_input(plan, task)["task_id"]}
                for task in plan["tasks"]
            ]
            return 0, {"status": "valid", "selector_contract": {"tasks": tasks}}, ""

        def initialize(conn, config, run_id, *, now_fn):
            run = store.load_run(conn, run_id)
            state_machine._handle_init(conn, config, run, now_fn)
            return state_machine.build_summary(conn, run_id)

        buf = io.StringIO()
        with (
            redirect_stdout(buf),
            patch.object(state_machine, "drive", initialize),
            patch.object(integrations, "repo_status", repo_status),
            patch.object(integrations, "validate_plan", validate_plan),
        ):
            code = cli.main(["--db", str(self.db), "--state-dir", str(self.state), *args])
        result = json.loads(buf.getvalue())
        self.assertEqual(code, expected_code, result)
        return result

    def test_replans_and_replacement_branch_share_only_the_explicit_identity(self):
        source = ["--plan", str(self.plan_file), "--task-id", "reader"]
        review = ["review", "--repo", str(self.repo), "--base", "main"]
        expected = set()
        self.task["work_item_id"] = "W1"
        for branch in ("pr-one", "pr-two"):
            _git(self.repo, "switch", "-c", branch, "main")
            _commit_file(self.repo, "page.txt", branch)
            self.write_plan(branch)
            start = self.invoke("start", *source)
            checked = self.invoke(*review, *(source if branch == "pr-one" else ["--work-item-id", "W1"]),
                                  expected_code=1)
            self.assertEqual(start["state"], "PLAN_VALIDATED")
            self.assertEqual(checked["state"], "PLAN_VALIDATED")
            expected.update([start["run_id"], checked["run_id"]])
        self.assertEqual(len(expected), 4)

        del self.task["work_item_id"]
        self.write_plan("legacy")
        legacy = [self.invoke("start", *source), self.invoke(*review, expected_code=1)]
        with closing(store.connect(self.db)) as conn:
            linked = {r[0] for r in conn.execute("SELECT run_id FROM work_item_runs WHERE work_item_id='W1'")}
            self.assertEqual(linked, expected)
            for run in legacy:
                self.assertEqual(store.load_run(conn, run["run_id"])["state"], "PLAN_VALIDATED")
        for run in legacy:
            self.assertEqual(self.invoke("status", "--run-id", run["run_id"])["state"], "PLAN_VALIDATED")

    def test_legacy_item_read_does_not_migrate_and_unlinked_plan_stays_unlinked(self):
        with closing(store.connect(self.db)) as conn:
            conn.execute("DROP TABLE work_item_display")
        self.db.chmod(0o400)
        try:
            item = self.invoke("work-item", "status", "--id", "W1")
            self.assertNotIn("display_title", item)
            for suffix in ("-wal", "-shm"):
                self.assertFalse(Path(str(self.db) + suffix).exists())
        finally:
            self.db.chmod(0o600)
        import sqlite3
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='work_item_display'").fetchone())
        self.task.update(display_title="문서 검색", display_summary="현재 문서에서 검색합니다.")
        self.write_plan("unlinked")
        result = self.invoke("start", "--plan", str(self.plan_file), "--task-id", "reader")
        self.assertEqual(result["display_title"], self.task["display_title"])
        self.assertEqual(self.invoke("work-item", "status", "--id", "W1")["runs"], [])

    def test_plan_registration_before_first_run(self):
        self.task.update(work_item_id="W2", display_title="검색 결과 이동", display_summary="키보드로 이동합니다.")
        self.write_plan("before")
        args = ["work-item", "register", "--project", "reader", "--title", "Search",
                "--acceptance", "Next result", "--candidate-sha", "a"*40, "--require-role", "code",
                "--plan", str(self.plan_file), "--task-id", "reader"]
        self.invoke(*args, "--id", "other", expected_code=2)
        item = self.invoke(*args, "--id", "W2")
        self.assertEqual(item["runs"], [])
        self.assertEqual(item["display_title"], self.task["display_title"])
        self.assertEqual(self.invoke("work-item", "status", "--id", "W2")["display_summary"],
                         self.task["display_summary"])

    def test_public_display_is_stable_for_replans_and_review_without_plan(self):
        source = ["--plan", str(self.plan_file), "--task-id", "reader"]
        review = ["review", "--repo", str(self.repo), "--base", "main"]
        _git(self.repo, "switch", "-c", "display", "main")
        _commit_file(self.repo, "page.txt", "display")
        fields = dict(display_title="읽기 위치 복원", display_summary="문서를 열면 읽던 위치가 나옵니다.")
        self.task.update(work_item_id="W1", **fields)
        self.write_plan("first")
        data = json.loads(self.plan_file.read_text())
        data["schema_version"] = 2
        self.plan_file.write_text(json.dumps(data))
        first = self.invoke("start", *source)
        self.write_plan("second")
        second = self.invoke(*review, *source, expected_code=1)
        third = self.invoke(*review, "--work-item-id", "W1", expected_code=1)
        for run in (first, second, third, self.invoke("status", "--run-id", third["run_id"]),
                    self.invoke("work-item", "status", "--id", "W1"),
                    self.invoke("work-item", "list")["items"][0]):
            self.assertEqual({key: run[key] for key in fields}, fields)
        self.task["display_title"] = "다른 목표"
        self.write_plan("conflict")
        self.invoke("start", *source, expected_code=2)
        del self.task["display_summary"]
        self.write_plan("partial")
        self.invoke(*review, *source, expected_code=2)
        with closing(store.connect(self.db)) as conn:
            self.assertEqual(len(store.list_runs(conn)), 3)

    def test_work_item_reads_do_not_create_admission_lock(self):
        locks = self.state / "locks"
        self.assertFalse(locks.exists())
        self.assertEqual(self.invoke("work-item", "status", "--id", "W1")["work_item_id"], "W1")
        self.assertEqual([item["work_item_id"] for item in self.invoke("work-item", "list")["items"]], ["W1"])
        self.assertEqual(self.invoke("work-item", "events")["events"], [])
        self.assertFalse(locks.exists())

    def test_conflicts_or_incomplete_review_source_leave_no_run(self):
        self.task["work_item_id"] = "W1"
        self.write_plan("plan")
        source = ["--plan", str(self.plan_file), "--task-id", "reader", "--work-item-id", "other"]
        for command in (["start"], ["review", "--repo", str(self.repo)]):
            result = self.invoke(*command, *source, expected_code=2)
            self.assertEqual(result["error"], "work_item_id_conflicts_with_plan_task")
        self.invoke("review", "--repo", str(self.repo), "--task-id", "reader", expected_code=2)
        with closing(store.connect(self.db)) as conn:
            self.assertFalse(store.list_runs(conn))
