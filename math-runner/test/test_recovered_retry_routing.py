from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from math_runner.adapters import CliRequest
from math_runner.adapters.opencode import OpencodeAdapter, worker_output
from math_runner import state_machine


def _events(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


def _cand(pid="a"):
    return {"id": pid, "executor": "codex", "model": "gpt-6.2-sol", "effort": "high",
            "quota_group": "chatgpt-primary"}


class MathRecoveredRetryTests(unittest.TestCase):
    def test_plain_text_worker_recovers_from_retry(self):
        events = [
            {"type": "step_start", "sessionID": "parent"},
            {"type": "retry", "sessionID": "parent", "message": "429 Retry-After: 5"},
            {"type": "text", "sessionID": "parent",
             "part": {"messageID": "m1", "id": "p1", "text": "Finished updating section 2."}},
            {"type": "step_finish", "sessionID": "parent", "part": {"messageID": "m1", "reason": "stop"}},
        ]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "log"
            path.write_text(_events(*events))
            parent, output, failure = worker_output(path)
            self.assertEqual(parent, "parent")
            self.assertIsNone(failure)
            self.assertIn("Finished updating section 2.", output)

    def test_unrecovered_retry_preserved(self):
        events = [
            {"type": "step_start", "sessionID": "parent"},
            {"type": "retry", "sessionID": "parent", "message": "429 Retry-After: 5"},
        ]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "log"
            path.write_text(_events(*events))
            _, output, failure = worker_output(path)
            self.assertEqual(output, "")
            self.assertIn("429", failure)

    def test_adapter_envelope_keys_match_runner(self):
        result = {"status": "completed", "changed_files": [], "summary": "ok",
                  "remaining_issues": [], "question": None}
        req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="test")
        for key in ("structuredOutput", "data"):
            with self.subTest(key=key):
                self.assertEqual(
                    OpencodeAdapter().parse_output(req, json.dumps({key: result}), None)[1], result)


class RefreshDefaultCandidatesRouteBindingTests(unittest.TestCase):
    def _refresh(self, ctx, fresh_candidates):
        with tempfile.TemporaryDirectory() as root:
            catalog = Path(root) / "catalog.json"
            catalog.write_text("{}")
            ctx["routing_request"] = {"catalog_path": str(catalog)}
            fresh = {"status": "assigned", "resolved_catalog_sha": "x",
                     "candidates": fresh_candidates, "deferred_candidates": [],
                     "candidate_order": [c["id"] for c in fresh_candidates]}
            with mock.patch.object(state_machine.selector, "resolve_routing_candidates", return_value=fresh):
                state_machine._refresh_default_candidates(object(), Path(root), ctx, now=100)

    def test_pre_upgrade_checkpoint_routes_are_backfilled(self):
        cand = _cand()
        ctx = {"candidates": [cand], "deferred_candidates": [],
               "resume_sessions": {"a": "sess-a"}}  # no resume_session_routes (pre-upgrade)
        self._refresh(ctx, [dict(cand)])
        from math_runner.route_binding import _candidate_route
        self.assertEqual(ctx["resume_sessions"], {"a": "sess-a"})
        self.assertEqual(ctx["resume_session_routes"], {"a": _candidate_route(cand)})

    def test_mismatched_route_binding_is_pruned(self):
        cand = _cand()
        other = dict(cand, model="gpt-other")
        ctx = {"candidates": [cand], "deferred_candidates": [],
               "resume_sessions": {"a": "sess-a"},
               "resume_session_routes": {"a": {"executor": "codex", "model": "gpt-other", "effort": "high"}}}
        self._refresh(ctx, [dict(cand)])
        self.assertEqual(ctx["resume_sessions"], {})
        self.assertEqual(ctx["resume_session_routes"], {})


if __name__ == "__main__":
    unittest.main()
