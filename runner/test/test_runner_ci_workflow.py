from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/runner-test.yml"
REPO = "kimpossible-TY/agent_machinery"
OWNER = "kimpossible-TY"
CONTEXT = "omb-runner/merge"
TARGET = f"https://github.com/{REPO}/pull/31"
BASE, HEAD, MERGE = (digit * 40 for digit in "abc")
MERGED = "d" * 40
PUBLISHED_AT = "2026-12-27T04:00:00Z"
HEAD_STATUSES = f"commits/{HEAD}/statuses?per_page=100"


class RunnerCIWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = WORKFLOW.read_text(encoding="utf-8")

    def test_ordinary_pr_keeps_its_trigger_and_single_linux_test(self):
        triggers = self.workflow.split("\non:\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(textwrap.dedent(triggers), textwrap.dedent('''\
            pull_request:
              paths:
                - "runner/**"
                - "common-tools/**"
                - ".github/workflows/runner-test.yml"
            status:'''))

        gate, tests = self.workflow.split("\n  candidate:\n", 1)[1].split("\n  unittest:\n", 1)
        self.assertIn("github.event_name == 'status'", gate)
        self.assertIn("github.ref == 'refs/heads/main'", gate)
        self.assertIn(f"github.repository == '{REPO}'", gate)
        self.assertIn(f"github.event.context == '{CONTEXT}'", gate)
        self.assertIn("github.event.state == 'success'", gate)
        self.assertIn(f"github.event.sender.login == '{OWNER}'", gate)
        self.assertIn("github.event_name == 'pull_request'", tests)
        self.assertIn("needs.candidate.result == 'success' && needs.candidate.outputs.sha", tests)
        self.assertIn(
            "fromJSON(needs.candidate.outputs.sha && "
            "'[\"ubuntu-latest\", \"macos-latest\"]' || '[\"ubuntu-latest\"]')",
            tests,
        )
        self.assertIn("ref: ${{ needs.candidate.outputs.sha }}", tests)
        self.assertIn("persist-credentials: false", tests)
        self.assertNotIn("uses: actions/checkout", gate)
        self.assertNotIn("GH_TOKEN", tests)
        self.assertNotIn(": write", self.workflow)
        self.assertNotIn("concurrency:", self.workflow)
        self.assertIn("fail-fast: false", tests)
        self.assertIn('python-version: "3.11"', tests)
        self.assertIn("working-directory: runner", tests)
        self.assertIn("PYTHONPATH: src", tests)
        self.assertIn("OMB_TASK_PLANNER_BIN: ${{ github.workspace }}/runner/test/fixtures/task-planner", tests)
        self.assertIn("run: python3 -B -m unittest discover -s test", tests)
        self.assertIn("format('runner-test final head {0}', github.event.sha)", self.workflow)

    @staticmethod
    def event(sha=HEAD, status_id=102):
        return {
            "sha": sha, "id": status_id, "target_url": TARGET, "context": CONTEXT,
            "state": "success", "sender": {"login": OWNER}, "repository": {"full_name": REPO},
            "branches": [],
        }

    @staticmethod
    def status(status_id, created_at):
        return {
            "id": status_id, "target_url": TARGET, "context": CONTEXT, "state": "success",
            "creator": {"login": OWNER}, "created_at": created_at,
        }

    def responses(self):
        return {
            "pulls/31": {
                "state": "open", "draft": False, "user": {"login": OWNER},
                "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPO}},
                "head": {"ref": "feature", "sha": HEAD, "repo": {"full_name": REPO}},
                "merge_commit_sha": MERGE,
            },
            HEAD_STATUSES: [
                [{"context": "other-ci"}], [self.status(102, PUBLISHED_AT)],
            ],
            f"commits/{MERGE}/statuses?per_page=100": [[self.status(101, PUBLISHED_AT)]],
            f"git/commits/{MERGE}": {"parents": [{"sha": BASE}, {"sha": HEAD}]},
            "git/ref/heads/main": {"object": {"sha": BASE}},
        }

    def merged_responses(self, **changes):
        responses = self.responses()
        pull = responses["pulls/31"]
        pull.update({"state": "closed", "merged": True, "merged_at": PUBLISHED_AT,
                     "merge_commit_sha": MERGED, **changes})
        pull["base"]["sha"] = MERGED
        # The source branch is gone. The PR snapshot still names its final head.
        return {"pulls/31": pull, HEAD_STATUSES: responses[HEAD_STATUSES]}

    def resolve(self, event, responses):
        script = re.search(r"^ +python3 - <<'PY'\n(.*?)^ +PY$", self.workflow, re.M | re.S)
        self.assertIsNotNone(script, "Could not find the workflow's candidate validation script")
        source = compile(textwrap.dedent(script[1]), str(WORKFLOW), "exec")
        calls = []

        def api(command, *, timeout):
            self.assertEqual(command[:2], ["gh", "api"])
            resource = command[2].removeprefix(f"repos/{REPO}/")
            self.assertEqual(command[2], f"repos/{REPO}/{resource}")
            self.assertEqual(command[3:], ["--paginate", "--slurp"] if "/statuses?" in resource else [])
            self.assertEqual(timeout, 60)
            calls.append(resource)
            response = responses[resource]
            if resource.startswith("pulls/") and isinstance(response, list):
                response = response.pop(0)
            if isinstance(response, subprocess.CalledProcessError):
                raise response
            return json.dumps(response).encode()

        with tempfile.TemporaryDirectory() as directory:
            event_path = Path(directory) / "event.json"
            event_path.write_text(json.dumps(event), encoding="utf-8")
            output_path = Path(directory) / "output"
            env = {"GITHUB_EVENT_PATH": str(event_path), "GITHUB_OUTPUT": str(output_path)}
            with (patch.dict(os.environ, env), patch.object(subprocess, "check_output", side_effect=api),
                  redirect_stdout(io.StringIO())):
                exec(source, {})
            return (output_path.read_text(encoding="utf-8") if output_path.exists() else ""), calls

    def test_only_the_head_of_the_published_pair_selects_a_matrix(self):
        responses = self.responses()
        # The merge notification can be delivered first, when the head status does not yet exist.
        self.assertEqual(self.resolve(self.event(MERGE, 101), {"pulls/31": responses["pulls/31"]}),
                         ("", ["pulls/31"]))
        self.assertEqual(self.resolve(self.event(), responses), (f"sha={HEAD}\n", [*responses, "pulls/31"]))
        # A merge notification delivered after the head still cannot select tests.
        self.assertEqual(self.resolve(self.event(MERGE, 101), responses), ("", ["pulls/31"]))

    def test_delayed_event_selects_final_head_after_merge_without_branch_or_synthetic_ref(self):
        # GitHub can record a merge commit, a squash/rebase result, or the head itself.
        for merge_sha, merged_at in ((MERGE, PUBLISHED_AT), (MERGED, "2026-12-27T04:00:05Z"), (HEAD, PUBLISHED_AT)):
            with self.subTest(merge_sha=merge_sha):
                responses = self.merged_responses(merge_commit_sha=merge_sha, merged_at=merged_at)
                self.assertEqual(self.resolve(self.event(), responses), (f"sha={HEAD}\n", list(responses)))
                for other_sha in (MERGE, MERGED):
                    self.assertEqual(self.resolve(self.event(other_sha, 101), responses), ("", ["pulls/31"]))

    def test_merge_during_open_validation_selects_the_same_head(self):
        for change in ("main advanced", "merge object unavailable", "candidate unavailable", "open checks passed"):
            with self.subTest(change=change):
                responses = self.responses()
                pull = responses["pulls/31"]
                responses["pulls/31"] = [pull, self.merged_responses()["pulls/31"]]
                if change == "main advanced":
                    responses["git/ref/heads/main"]["object"]["sha"] = MERGED
                elif change == "merge object unavailable":
                    responses[f"git/commits/{MERGE}"] = subprocess.CalledProcessError(1, "gh api")
                elif change == "candidate unavailable":
                    pull["merge_commit_sha"] = None
                self.assertEqual(self.resolve(self.event(), responses)[0], f"sha={HEAD}\n")

    def test_an_open_candidate_that_becomes_ineligible_is_rejected(self):
        new_head = {"sha": MERGED, "repo": {"full_name": REPO}}
        for change in (
            {"state": "closed", "merged": False}, {"head": new_head}, {"merge_commit_sha": MERGED},
            {"state": "closed", "merged": True, "merged_at": PUBLISHED_AT, "head": new_head},
        ):
            with self.subTest(change=change):
                responses = self.responses()
                pull = responses["pulls/31"]
                responses["pulls/31"] = [pull, {**pull, **change}]
                self.assertEqual(self.resolve(self.event(), responses)[0], "")

    def test_merged_pull_still_requires_author_repository_base_and_final_head(self):
        for change in (
            {"merged": False}, {"merged_at": None}, {"draft": True}, {"user": {"login": "other"}},
            {"head": {"sha": MERGED, "repo": {"full_name": REPO}}},
            {"head": {"sha": HEAD, "repo": {"full_name": "fork/agent_machinery"}}},
            {"base": {"ref": "main", "repo": {"full_name": "fork/agent_machinery"}}},
            {"base": {"ref": "release", "repo": {"full_name": REPO}}},
        ):
            with self.subTest(change=change):
                responses = self.merged_responses(**change)
                self.assertEqual(self.resolve(self.event(), responses), ("", ["pulls/31"]))

    def test_merged_head_requires_the_latest_owner_success_for_this_pr_before_merge(self):
        for change in (
            {"id": 103}, {"state": "failure"}, {"state": "pending"}, {"creator": {"login": "other"}},
            {"target_url": TARGET.replace("/31", "/32")}, {"created_at": "2026-12-27T04:00:01Z"},
            {"created_at": None},
        ):
            with self.subTest(change=change):
                responses = self.merged_responses()
                statuses = responses[HEAD_STATUSES]
                statuses[0].insert(0, {**statuses[1][0], **change})
                self.assertEqual(self.resolve(self.event(), responses), ("", list(responses)))

        # Even with the same head in two PRs, a status for another PR is unusable.
        responses = self.merged_responses()
        responses["pulls/32"] = responses.pop("pulls/31")
        event = {**self.event(), "target_url": TARGET.replace("/31", "/32")}
        self.assertEqual(self.resolve(event, responses), ("", ["pulls/32", HEAD_STATUSES]))

    def test_api_failure_is_reported_if_the_pr_is_still_open(self):
        responses = self.responses()
        error = subprocess.CalledProcessError(1, "gh api")
        responses[f"git/commits/{MERGE}"] = error
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            self.resolve(self.event(), responses)
        self.assertIs(raised.exception, error)

    def test_unrelated_failed_or_malformed_events_use_no_api(self):
        for change in (
            {"context": "unrelated"}, {"state": "failure"}, {"state": "pending"},
            {"sender": {"login": "another-publisher"}}, {"repository": {"full_name": "elsewhere/repo"}},
            {"target_url": None}, {"target_url": TARGET + "/checks"}, {"target_url": TARGET + "?x=1"},
            {"target_url": TARGET.replace("github.com", "example.test")},
            {"sha": HEAD + "\nsha=main"}, {"id": None},
        ):
            with self.subTest(change=change):
                self.assertEqual(self.resolve({**self.event(), **change}, {}), ("", []))

    def test_stale_or_ineligible_pr_is_rejected_regardless_of_event_branches(self):
        event = {**self.event(), "branches": [{"name": "main", "commit": {"sha": HEAD}}]}
        for path, value in (
            (("head", "sha"), "d" * 40), (("state",), "closed"), (("draft",), True),
            (("base", "ref"), "release"), (("user", "login"), "another-author"),
            (("head", "repo", "full_name"), "fork/agent_machinery"),
            (("base", "repo", "full_name"), "fork/agent_machinery"),
        ):
            with self.subTest(path=path, value=value):
                pull = self.responses()["pulls/31"]
                field = pull
                for key in path[:-1]:
                    field = field[key]
                field[path[-1]] = value
                self.assertEqual(self.resolve(event, {"pulls/31": pull}), ("", ["pulls/31"]))

    def test_live_statuses_must_match_the_event_and_the_current_pair(self):
        for role, change in (
            (HEAD, {"id": 103}), (HEAD, {"state": "failure"}), (HEAD, {"creator": {"login": "other"}}),
            (MERGE, {"state": "failure"}), (MERGE, {"target_url": TARGET.replace("31", "32")}),
            (MERGE, {"created_at": "2026-12-27T04:00:02Z"}),
        ):
            with self.subTest(role=role, change=change):
                responses = self.responses()
                responses[f"commits/{role}/statuses?per_page=100"][-1][0].update(change)
                self.assertEqual(self.resolve(self.event(), responses)[0], "")

        responses = self.responses()
        responses[f"commits/{MERGE}/statuses?per_page=100"] = [[]]
        self.assertEqual(self.resolve(self.event(), responses)[0], "")

    def test_main_advance_or_stale_merge_commit_prevents_final_tests(self):
        responses = self.responses()
        responses["git/ref/heads/main"]["object"]["sha"] = "d" * 40
        self.assertEqual(self.resolve(self.event(), responses)[0], "")
        responses["pulls/31"]["base"]["sha"] = "d" * 40
        self.assertEqual(self.resolve(self.event(), responses)[0], "")

        for merge_sha in (None, HEAD):
            with self.subTest(merge_sha=merge_sha):
                responses = self.responses()
                responses["pulls/31"]["merge_commit_sha"] = merge_sha
                self.assertEqual(self.resolve(self.event(), responses),
                                 ("", ["pulls/31", HEAD_STATUSES, "pulls/31"]))


if __name__ == "__main__":
    unittest.main()
