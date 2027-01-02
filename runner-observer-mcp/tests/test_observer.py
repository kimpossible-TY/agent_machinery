"""Offline acceptance tests for runner-observer-mcp.

Every database is created under a temporary directory from the real
``omb_runner.store.SCHEMA_SQL``.  No live store, credentials, network or
server launch is used.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve()
PACKAGE_ROOT = HERE.parents[1]
REPO_ROOT = HERE.parents[2]
sys.path.insert(0, str(PACKAGE_ROOT))
sys.path.insert(0, str(REPO_ROOT / "runner" / "src"))

from omb_runner.store import SCHEMA_SQL  # noqa: E402

import events as events_mod  # noqa: E402
import reader as reader_mod  # noqa: E402
import server as server_mod  # noqa: E402
from functools import partial
from events import ShadowEvaluator, ShadowStore, evaluate_notification  # noqa: E402
from reader import ObserverConfig, ObserverError, Reader  # noqa: E402

Evidence = partial(events_mod.Evidence, generation="gen-1", project="lagrangian")

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
FP_F = "f" * 64
FP_G = "e" * 64
NOW = 10_000


class FakeClock:
    def __init__(self, now: int = NOW):
        self.now = now

    def time(self) -> float:
        return float(self.now)


def code_of(exc: Exception) -> str:
    return getattr(exc, "code", repr(exc))


class ObserverTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self.root = str(self.tmpdir / "repo")
        Path(self.root).mkdir()
        self.db = self.tmpdir / "runner.db"
        self.conn = sqlite3.connect(str(self.db))
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()
        self.addCleanup(self.conn.close)
        self.clock = FakeClock()
        self.config = ObserverConfig(
            db_path=self.db,
            project_root=self.root,
            project="lagrangian",
            source_generation="gen-1",
            cursor_secret=b"k" * 32,
        )

    def reader(self, *, config: ObserverConfig | None = None, clock: FakeClock | None = None) -> Reader:
        clock = clock or self.clock
        return Reader(config or self.config, time_fn=clock.time)

    def add_run(
        self,
        run_id: str,
        *,
        state: str = "EXECUTING",
        canonical: str | None | object = ...,
        repo_root: str | None = None,
        base_sha: str = SHA_A,
        current_sha: str | None = SHA_A,
        resolved_catalog_sha: str | None = None,
        pause_reason: str | None = None,
        resume_after: int | None = None,
        owner_pid: int | None = None,
        heartbeat_at: int | None = None,
        retry_count: int = 0,
        max_retries: int = 2,
        authorized: bool = True,
        context: dict | None = None,
        created_at: int = 1_000,
        updated_at: int = 1_000,
        plan_id: str = "plan-1",
        task_id: str = "task-1",
    ) -> None:
        canonical_value = self.root if canonical is ... else canonical
        self.conn.execute(
            """
            INSERT INTO runs (
              run_id, plan_id, task_id, selector_task_id, bead_id, repo_root,
              canonical_repo_root, base_sha, current_sha, resolved_catalog_sha,
              state, retry_count, max_retries, authorized, pause_reason,
              resume_after, owner_pid, heartbeat_at, context_json, created_at, updated_at
            ) VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                plan_id,
                task_id,
                repo_root if repo_root is not None else self.root,
                canonical_value,
                base_sha,
                current_sha,
                resolved_catalog_sha,
                state,
                retry_count,
                max_retries,
                1 if authorized else 0,
                pause_reason,
                resume_after,
                owner_pid,
                heartbeat_at,
                json.dumps(context or {}),
                created_at,
                updated_at,
            ),
        )
        self.conn.commit()

    def update_run(self, run_id: str, **values) -> None:
        if "context" in values:
            values["context_json"] = json.dumps(values.pop("context"))
        assignments = ", ".join(f"{key} = ?" for key in values)
        self.conn.execute(
            f"UPDATE runs SET {assignments} WHERE run_id = ?",
            (*values.values(), run_id),
        )
        self.conn.commit()

    def add_attempt(
        self,
        run_id: str,
        step_name: str,
        *,
        attempt: int = 1,
        status: str = "ok",
        executor: str | None = "codex",
        profile_id: str | None = "profile-a",
        model: str | None = "model-a",
        quota_group: str | None = "quota-a",
        exit_code: int | None = 0,
        started_at: int = 1_000,
        finished_at: int | None = 1_000,
        result: dict | None = None,
        stdout_log_path: str | None = "/tmp/secret-stdout.log",
    ) -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO step_attempts (
              run_id, step_name, attempt, executor, profile_id, model, quota_group,
              cli_session_id, exit_code, status, stdout_log_path, stderr_log_path,
              result_json, evidence_sha256, started_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, ?, NULL, ?, ?)
            """,
            (
                run_id,
                step_name,
                attempt,
                executor,
                profile_id,
                model,
                quota_group,
                exit_code,
                status,
                stdout_log_path,
                json.dumps(result) if result is not None else None,
                started_at,
                finished_at,
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def add_event(
        self,
        run_id: str,
        from_state: str,
        to_state: str,
        *,
        at: int = 1_000,
        reason: str = "test_transition",
        attempt_id: int | None = None,
    ) -> int:
        cursor = self.conn.execute(
            "INSERT INTO transition_events (run_id, at, from_state, to_state, reason, attempt_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, at, from_state, to_state, reason, attempt_id),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def paused_run(
        self,
        run_id: str,
        *,
        reason: str = "needs_approval",
        state: str = "PAUSED_APPROVAL",
        current_sha: str = SHA_A,
        context: dict | None = None,
        updated_at: int = 1_000,
    ) -> int:
        self.add_run(
            run_id,
            state=state,
            pause_reason=reason,
            current_sha=current_sha,
            context=context or {},
            updated_at=updated_at,
        )
        return self.add_event(
            run_id,
            "EXECUTING" if state == "PAUSED_APPROVAL" else "EXECUTING",
            state,
            at=updated_at,
            reason=reason,
        )


# ---------------------------------------------------------------------------
# Case 1: stdio MCP JSON-RPC shape, exact tools, trusted identity, rejection.
# ---------------------------------------------------------------------------
class Case1McpContractTest(ObserverTestBase):
    def test_initialize_and_exact_tool_list(self) -> None:
        self.add_run("run-a", canonical=self.root, current_sha=SHA_A)
        server = server_mod.RpcServer(self.config)
        init = server.handle({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", init["result"]["capabilities"])
        listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [tool["name"] for tool in listed["result"]["tools"]]
        self.assertEqual(names, ["list_runs", "get_run", "list_events"])
        for tool in listed["result"]["tools"]:
            self.assertFalse(tool["inputSchema"]["additionalProperties"])

    def test_tools_call_uses_text_and_structured_content(self) -> None:
        self.add_run("run-a", canonical=self.root, current_sha=SHA_A)
        server = server_mod.RpcServer(self.config)
        response = server.handle({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_runs", "arguments": {"project": "lagrangian"}},
        })
        result = response["result"]
        self.assertFalse(result.get("isError", False))
        self.assertEqual(result["structuredContent"]["schema_version"], 1)
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])

    def test_named_runs_survive_snapshot_detail_and_event_projection(self):
        names = {"_nightly", "review phase 2"}
        for name in names:
            self.paused_run(name)
        reader = self.reader()
        self.assertEqual({row["run_id"] for row in reader.list_runs("lagrangian")["items"]}, names)
        self.assertEqual({row["run_id"] for row in reader.list_events("lagrangian")["items"]}, names)
        for name in names:
            self.assertEqual(reader.get_run("lagrangian", name)["item"]["run_id"], name)
        for invalid in (" leading", "trailing ", "two\nlines", "a/b", "x" * 152):
            with self.assertRaises(ObserverError):
                reader.get_run("lagrangian", invalid)

    def test_deliver_length_run_id_is_listed_and_retrievable(self) -> None:
        run_id = "deliver-" + "a" * 143
        self.add_run(run_id, canonical=self.root, current_sha=SHA_A)
        self.assertEqual(self.reader().list_runs("lagrangian")["items"][0]["run_id"], run_id)
        result = server_mod.RpcServer(self.config).handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_run", "arguments": {"run_id": run_id}},
        })
        self.assertEqual(result["result"]["structuredContent"]["item"]["run_id"], run_id)
        self.assertEqual(server_mod.GET_RUN_SCHEMA["properties"]["run_id"]["maxLength"], len(run_id))

    def test_identity_paths_sql_and_unknown_arguments_are_rejected(self) -> None:
        self.add_run("run-a", canonical=self.root, current_sha=SHA_A)
        server = server_mod.RpcServer(self.config)
        overrides = [
            {"principal": "Supervisor"},
            {"identity": "Supervisor"},
            {"db_path": str(self.db)},
            {"repo_root": self.root},
            {"project_root": self.root},
            {"source_generation": "other"},
            {"secret": "x" * 32},
            {"sql": "SELECT * FROM runs"},
            {"path": "/tmp/x"},
            {"evidence": {"run_id": "run-a"}},
            {"fingerprint": FP_F},
            {"pm_text": "approved"},
            {"unknown": True},
        ]
        for extra in overrides:
            with self.subTest(extra=extra):
                response = server.handle({
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "list_runs",
                        "arguments": {"project": "lagrangian", **extra},
                    },
                })
                self.assertTrue(response["result"]["isError"])
                self.assertEqual(
                    response["result"]["structuredContent"]["error"]["code"],
                    "invalid_params",
                )
                self.assertNotIn(self.root, json.dumps(response))

    def test_unknown_arguments_on_get_run_and_events_are_rejected(self) -> None:
        server = server_mod.RpcServer(self.config)
        for name, args in (
            ("get_run", {"run_id": "run-a", "project": "lagrangian"}),
            ("list_events", {"project": "lagrangian", "after": 0, "state": "DONE"}),
        ):
            with self.subTest(name=name):
                response = server.handle({
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                })
                self.assertEqual(
                    response["result"]["structuredContent"]["error"]["code"],
                    "invalid_params",
                )

    def test_missing_and_out_of_scope_runs_are_not_found(self) -> None:
        self.add_run("other-run", canonical=str(self.tmpdir / "other"), current_sha=SHA_A)
        self.add_run("run-a", canonical=self.root, current_sha=SHA_A)
        server = server_mod.RpcServer(self.config)
        for run_id in ("missing-run", "other-run"):
            with self.subTest(run_id=run_id):
                response = server.handle({
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "get_run", "arguments": {"run_id": run_id}},
                })
                self.assertEqual(
                    response["result"]["structuredContent"]["error"]["code"],
                    "not_found",
                )

    def test_project_override_and_sql_like_state_are_rejected(self) -> None:
        self.add_run("run-a", canonical=self.root, current_sha=SHA_A)
        server = server_mod.RpcServer(self.config)
        wrong_project = server.handle({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "list_runs", "arguments": {"project": "other"}},
        })
        self.assertEqual(
            wrong_project["result"]["structuredContent"]["error"]["code"], "not_found"
        )
        injection = server.handle({
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "list_runs",
                "arguments": {"project": "lagrangian", "state": "DONE; DROP TABLE runs"},
            },
        })
        self.assertEqual(
            injection["result"]["structuredContent"]["error"]["code"], "invalid_params"
        )
        bad_run_id = server.handle({
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "get_run", "arguments": {"run_id": "run-a' OR 1=1"}},
        })
        self.assertEqual(
            bad_run_id["result"]["structuredContent"]["error"]["code"], "invalid_params"
        )

    def test_unknown_tool_and_protocol_errors(self) -> None:
        server = server_mod.RpcServer(self.config)
        unknown = server.handle({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "delete_runs", "arguments": {}},
        })
        self.assertEqual(
            unknown["result"]["structuredContent"]["error"]["code"], "invalid_params"
        )
        self.assertEqual(
            server.handle({"jsonrpc": "2.0", "id": 11, "method": "nope"})["error"]["code"],
            -32601,
        )
        self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_stdio_transport_emits_one_json_object_per_request(self) -> None:
        self.add_run("run-a", canonical=self.root, current_sha=SHA_A)
        server = server_mod.RpcServer(self.config)
        import io

        stdin = io.BytesIO(
            b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
            b'not-json\n'
            b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
        )
        stdout = io.StringIO()
        server_mod.serve(server, stdin=stdin, stdout=stdout)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["result"]["tools"][0]["name"], "list_runs")
        self.assertEqual(lines[1]["error"]["code"], -32700)
        self.assertEqual(lines[2]["result"], {})

    def test_oversized_request_is_rejected_before_parsing(self) -> None:
        import io

        server = server_mod.RpcServer(self.config)
        stdin = io.BytesIO(b"x" * (server_mod.MAX_REQUEST_BYTES + 10) + b"\n")
        stdout = io.StringIO()
        server_mod.serve(server, stdin=stdin, stdout=stdout)
        response = json.loads(stdout.getvalue())
        self.assertEqual(response["error"]["code"], -32600)

    def test_trusted_startup_arguments_and_secret_file(self) -> None:
        secret_file = self.tmpdir / "cursor.secret"
        secret_file.write_bytes(b"s" * 32 + b"\n")
        config = server_mod.load_config(
            [
                "--db",
                str(self.db),
                "--project-root",
                self.root,
                "--project",
                "lagrangian",
                "--source-generation",
                "gen-1",
                "--cursor-secret-file",
                str(secret_file),
            ],
            environ={},
        )
        self.assertEqual(config.db_path, self.db.absolute())
        self.assertEqual(config.cursor_secret, b"s" * 32)
        self.assertEqual(config.principal, "Supervisor")
        with self.assertRaises(SystemExit):
            import contextlib
            import io

            with contextlib.redirect_stderr(io.StringIO()):
                server_mod.load_config(
                    [
                        "--db",
                        str(self.db),
                        "--project-root",
                        self.root,
                        "--source-generation",
                        "gen-1",
                        "--cursor-secret-file",
                        str(secret_file),
                        "--principal",
                        "SomeoneElse",
                    ],
                    environ={},
                )


# ---------------------------------------------------------------------------
# Case 2: scope, allowlist, malformed fail-closed, read-only, deadlines.
# ---------------------------------------------------------------------------
class Case2ScopeAllowlistTest(ObserverTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.other_root = str(self.tmpdir / "other")
        Path(self.other_root).mkdir()
        self.add_run(
            "run-a",
            canonical=self.root,
            current_sha=SHA_A,
            context={
                "human_note": "human-secret-note",
                "question": "prompt-secret",
                "canonical_repo_root": self.root,
            },
        )
        self.add_attempt("run-a", "exec", status="ok", model="model-a")
        self.add_event("run-a", "INIT", "EXECUTING")
        self.add_run("run-b", canonical=self.other_root, current_sha=SHA_B)
        self.add_run("run-c", canonical=None, repo_root=self.root, current_sha=SHA_C)
        self.add_run(
            "run-d",
            canonical=None,
            repo_root=str(Path(self.root) / "worktree"),
            current_sha=SHA_D,
        )
        self.add_run("run-e", canonical=self.root, repo_root=self.other_root, current_sha=SHA_A)

    def test_scope_before_lookup_and_pagination(self) -> None:
        page = self.reader().list_runs("lagrangian")
        ids = [item["run_id"] for item in page["items"]]
        self.assertEqual(sorted(ids), ["run-a", "run-c", "run-e"])
        for run_id in ("run-b", "run-d"):
            with self.subTest(run_id=run_id):
                with self.assertRaises(ObserverError) as ctx:
                    self.reader().get_run("lagrangian", run_id)
                self.assertEqual(code_of(ctx.exception), "not_found")
        # Legacy rows are accepted only on the exact trusted root.
        self.assertEqual(
            self.reader().get_run("lagrangian", "run-c")["item"]["run_id"], "run-c"
        )

    def test_allowlist_has_no_paths_free_text_or_secret_fields(self) -> None:
        item = self.reader().get_run("lagrangian", "run-a")["item"]
        for forbidden in (
            "repo_root",
            "canonical_repo_root",
            "context",
            "stdout_log_path",
            "stderr_log_path",
            "human_note",
            "question",
            "evidence",
        ):
            self.assertNotIn(forbidden, item)
        blob = json.dumps(item)
        self.assertNotIn("human-secret-note", blob)
        self.assertNotIn("prompt-secret", blob)
        self.assertNotIn("/tmp/secret-stdout.log", blob)
        self.assertNotIn(self.root, blob)
        self.assertNotIn(self.other_root, blob)
        self.assertEqual(item["execution"]["model"], "model-a")

    def test_malformed_state_fails_closed(self) -> None:
        self.add_run(
            "run-bad",
            canonical=self.root,
            state="EXECUTING; DROP TABLE runs",
            current_sha=SHA_A,
        )
        page = self.reader().list_runs("lagrangian", limit=100)
        self.assertNotIn("run-bad", [item["run_id"] for item in page["items"]])
        with self.assertRaises(ObserverError) as ctx:
            self.reader().get_run("lagrangian", "run-bad")
        self.assertEqual(code_of(ctx.exception), "not_found")

    def test_missing_source_and_incompatible_schema(self) -> None:
        missing = ObserverConfig(
            db_path=self.tmpdir / "missing.db",
            project_root=self.root,
            project="lagrangian",
            source_generation="gen-1",
            cursor_secret=b"k" * 32,
        )
        with self.assertRaises(ObserverError) as ctx:
            self.reader(config=missing).list_runs("lagrangian")
        self.assertEqual(code_of(ctx.exception), "source_unavailable")

        bad_db = self.tmpdir / "bad.db"
        bad = sqlite3.connect(str(bad_db))
        bad.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, updated_at INTEGER)")
        bad.commit()
        bad.close()
        bad_config = ObserverConfig(
            db_path=bad_db,
            project_root=self.root,
            project="lagrangian",
            source_generation="gen-1",
            cursor_secret=b"k" * 32,
        )
        with self.assertRaises(ObserverError) as ctx:
            self.reader(config=bad_config).list_runs("lagrangian")
        self.assertEqual(code_of(ctx.exception), "unsupported_schema")

    def test_database_is_not_modified(self) -> None:
        import hashlib

        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        reader = self.reader()
        reader.list_runs("lagrangian", limit=100)
        reader.get_run("lagrangian", "run-a")
        reader.list_events("lagrangian")
        after = hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertFalse(Path(str(self.db) + "-wal").exists())

        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        finally:
            conn.close()
        self.db.chmod(0o400)
        try:
            reader.get_run("lagrangian", "run-a")
            for suffix in ("-wal", "-shm"):
                self.assertFalse(Path(str(self.db) + suffix).exists())
        finally:
            self.db.chmod(0o600)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE probe (id INTEGER)")
            conn.rollback()
        finally:
            conn.close()

    def test_deadline_is_enforced_per_call(self) -> None:
        ticks = iter([0.0, 0.0, 3.0, 3.0, 3.0])
        reader = Reader(self.config, time_fn=self.clock.time, monotonic_fn=lambda: next(ticks))
        with self.assertRaises(ObserverError) as ctx:
            reader.list_runs("lagrangian")
        self.assertEqual(code_of(ctx.exception), "deadline_exceeded")

    def test_sqlite_busy_respects_the_same_deadline(self) -> None:
        writer = sqlite3.connect(str(self.db), timeout=0.1)
        self.addCleanup(writer.close)
        writer.execute("BEGIN EXCLUSIVE")
        try:
            with self.assertRaises(ObserverError) as ctx:
                self.reader().list_runs("lagrangian")
            self.assertEqual(code_of(ctx.exception), "deadline_exceeded")
        finally:
            writer.rollback()

    def test_envelope_has_schema_source_and_utc_observed_at(self) -> None:
        page = self.reader().list_runs("lagrangian")
        self.assertEqual(page["schema_version"], 1)
        self.assertEqual(page["source"], {"generation": "gen-1", "project": "lagrangian"})
        self.assertRegex(page["observed_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


# ---------------------------------------------------------------------------
# Case 3: 25/100 pagination, stable snapshots, cursors, events, gaps.
# ---------------------------------------------------------------------------
class Case3PaginationTest(ObserverTestBase):
    def _seed_runs(self, count: int = 26, *, state: str = "EXECUTING", canonical: object = ...) -> list[str]:
        run_ids = [f"run-{index:02d}" for index in range(count)]
        for index, run_id in enumerate(run_ids):
            self.add_run(
                run_id,
                canonical=canonical,
                state=state,
                current_sha=SHA_A,
                updated_at=2_000 if index == 0 else 1_000,
            )
        return run_ids

    def test_default_25_and_stable_snapshot_tie_break(self) -> None:
        run_ids = self._seed_runs()
        reader = self.reader()
        first = reader.list_runs("lagrangian")
        self.assertEqual(first["page"]["limit"], 25)
        self.assertTrue(first["page"]["has_more"])
        self.assertEqual(first["items"][0]["run_id"], "run-00")
        self.assertEqual(
            [item["run_id"] for item in first["items"][1:]],
            sorted(run_ids[1:])[:24],
        )
        cursor = first["page"]["next_cursor"]

        self.add_run("run-99", canonical=self.root, current_sha=SHA_A, updated_at=9_999)
        second = reader.list_runs("lagrangian", cursor=cursor)
        self.assertEqual([item["run_id"] for item in second["items"]], ["run-25"])
        self.assertFalse(second["page"]["has_more"])
        self.assertIsNone(second["page"]["next_cursor"])

        fresh = reader.list_runs("lagrangian")
        self.assertEqual(fresh["items"][0]["run_id"], "run-99")

    def test_limit_clamps_and_invalid_limits(self) -> None:
        self._seed_runs()
        reader = self.reader()
        clamped = reader.list_runs("lagrangian", limit=101)
        self.assertEqual(clamped["page"]["limit"], 100)
        self.assertEqual(len(clamped["items"]), 26)
        self.assertEqual(reader.list_runs("lagrangian", limit=1000)["page"]["limit"], 100)
        for bad in (0, -1, True, "25", 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ObserverError) as ctx:
                    reader.list_runs("lagrangian", limit=bad)
                self.assertEqual(code_of(ctx.exception), "invalid_params")

    def test_registry_bound_eviction(self) -> None:
        self._seed_runs()
        reader = self.reader()
        first = reader.list_runs("lagrangian")
        cursor = first["page"]["next_cursor"]
        for _ in range(reader_mod.SNAPSHOT_REGISTRY_LIMIT):
            reader.list_runs("lagrangian")
        with self.assertRaises(ObserverError) as ctx:
            reader.list_runs("lagrangian", cursor=cursor)
        self.assertEqual(code_of(ctx.exception), "cursor_expired")
        self.assertEqual(len(reader.list_runs("lagrangian")["items"]), 25)

    def test_snapshot_expires_after_15_minutes(self) -> None:
        self._seed_runs()
        clock = FakeClock(5_000)
        reader = self.reader(clock=clock)
        first = reader.list_runs("lagrangian")
        cursor = first["page"]["next_cursor"]
        clock.now += reader_mod.SNAPSHOT_TTL_SECONDS + 1
        with self.assertRaises(ObserverError) as ctx:
            reader.list_runs("lagrangian", cursor=cursor)
        self.assertEqual(code_of(ctx.exception), "cursor_expired")
        self.assertEqual(len(reader.list_runs("lagrangian")["items"]), 25)

    def test_restart_tamper_filter_and_project_rejections(self) -> None:
        self._seed_runs()
        reader = self.reader()
        first = reader.list_runs("lagrangian")
        cursor = first["page"]["next_cursor"]

        restarted = self.reader()
        with self.assertRaises(ObserverError) as ctx:
            restarted.list_runs("lagrangian", cursor=cursor)
        self.assertEqual(code_of(ctx.exception), "cursor_expired")

        tampered = cursor[:-1] + ("A" if cursor[-1] != "A" else "B")
        with self.assertRaises(ObserverError) as ctx:
            reader.list_runs("lagrangian", cursor=tampered)
        self.assertEqual(code_of(ctx.exception), "cursor_expired")

        with self.assertRaises(ObserverError) as ctx:
            reader.list_runs("lagrangian", state="DONE", cursor=cursor)
        self.assertEqual(code_of(ctx.exception), "cursor_expired")

        with self.assertRaises(ObserverError) as ctx:
            reader.list_runs("other", cursor=cursor)
        self.assertEqual(code_of(ctx.exception), "not_found")

        resized = reader.list_runs("lagrangian", cursor=cursor, limit=10)
        self.assertEqual(resized["page"]["limit"], 10)
        self.assertEqual([item["run_id"] for item in resized["items"]], ["run-25"])

        wrong_principal = reader._encode_cursor({
            "v": 1,
            "k": "runs",
            "g": "gen-1",
            "p": "lagrangian",
            "pr": "SomeoneElse",
            "state": None,
            "s": cursor.split(".")[0],
            "offset": 25,
            "limit": 25,
        })
        with self.assertRaises(ObserverError) as ctx:
            reader.list_runs("lagrangian", cursor=wrong_principal)
        self.assertEqual(code_of(ctx.exception), "cursor_expired")

    def test_cursor_hides_other_project_ids_and_counts(self) -> None:
        self._seed_runs()
        self.add_run("other-secret-run", canonical=str(self.tmpdir / "other"), current_sha=SHA_B)
        reader = self.reader()
        cursor = reader.list_runs("lagrangian")["page"]["next_cursor"]
        self.assertNotIn("other-secret-run", cursor)
        page = reader.list_runs("lagrangian", cursor=cursor)
        self.assertNotIn("other-secret-run", json.dumps(page))

    def _seed_events(self, count: int = 30) -> list[int]:
        self.add_run("event-run", canonical=self.root, current_sha=SHA_A)
        seqs = []
        for index in range(count):
            seqs.append(
                self.add_event(
                    "event-run",
                    "EXECUTING",
                    "EXECUTING" if index % 2 == 0 else "VERIFYING",
                    at=5_000,
                    reason=f"step_{index}",
                )
            )
        return seqs

    def test_events_paginate_by_sequence_and_empty_poll_resumes(self) -> None:
        seqs = self._seed_events()
        reader = self.reader()
        first = reader.list_events("lagrangian")
        self.assertEqual(first["page"]["limit"], 25)
        self.assertEqual([item["seq"] for item in first["items"]], seqs[:25])
        self.assertTrue(first["page"]["has_more"])
        second = reader.list_events("lagrangian", after=first["page"]["next_cursor"])
        self.assertEqual([item["seq"] for item in second["items"]], seqs[25:])
        self.assertFalse(second["page"]["has_more"])

        empty = reader.list_events("lagrangian", after=second["page"]["next_cursor"])
        self.assertEqual(empty["items"], [])
        new_seq = self.add_event("event-run", "VERIFYING", "EXECUTING", at=5_001)
        resumed = reader.list_events("lagrangian", after=empty["page"]["next_cursor"])
        self.assertEqual([item["seq"] for item in resumed["items"]], [new_seq])

    def test_event_cursor_survives_restart_and_detects_retention_gap(self) -> None:
        seqs = self._seed_events()
        first = self.reader().list_events("lagrangian", limit=1)
        cursor = first["page"]["next_cursor"]
        restarted = self.reader()
        self.assertEqual(
            [item["seq"] for item in restarted.list_events("lagrangian", after=cursor)["items"]],
            seqs[1:2],
        )
        self.conn.execute("DELETE FROM transition_events WHERE seq = ?", (seqs[0],))
        self.conn.commit()
        with self.assertRaises(ObserverError) as ctx:
            restarted.list_events("lagrangian", after=cursor)
        self.assertEqual(code_of(ctx.exception), "cursor_expired")
        self.assertEqual(
            restarted.list_events("lagrangian")["items"][0]["seq"], seqs[1]
        )

    def test_event_cursor_detects_a_middle_retention_gap(self) -> None:
        seqs = self._seed_events(5)
        cursor = self.reader().list_events("lagrangian", limit=1)["page"]["next_cursor"]
        self.conn.execute("DELETE FROM transition_events WHERE seq = ?", (seqs[1],))
        self.conn.commit()
        with self.assertRaises(ObserverError) as ctx:
            self.reader().list_events("lagrangian", after=cursor)
        self.assertEqual(code_of(ctx.exception), "cursor_expired")
        fresh = self.reader().list_events("lagrangian", limit=100)
        self.assertEqual([item["seq"] for item in fresh["items"]], [seqs[0], *seqs[2:]])

    def test_event_cursor_rejects_generation_change_and_allows_page_resize(self) -> None:
        seqs = self._seed_events()
        reader = self.reader()
        cursor = reader.list_events("lagrangian", limit=1)["page"]["next_cursor"]
        resized = reader.list_events("lagrangian", after=cursor, limit=2)
        self.assertEqual(resized["page"]["limit"], 2)
        self.assertEqual([item["seq"] for item in resized["items"]], seqs[1:3])
        other_generation = ObserverConfig(
            db_path=self.db,
            project_root=self.root,
            project="lagrangian",
            source_generation="gen-2",
            cursor_secret=b"k" * 32,
        )
        with self.assertRaises(ObserverError) as ctx:
            self.reader(config=other_generation).list_events("lagrangian", after=cursor)
        self.assertEqual(code_of(ctx.exception), "cursor_expired")

    def test_unrelated_events_are_not_counted_or_exposed(self) -> None:
        self._seed_events(2)
        other_root = str(self.tmpdir / "other")
        Path(other_root).mkdir(exist_ok=True)
        self.add_run("other-event-run", canonical=other_root, current_sha=SHA_B)
        self.add_event("other-event-run", "INIT", "EXECUTING", at=1_000)
        page = self.reader().list_events("lagrangian", limit=100)
        self.assertEqual([item["run_id"] for item in page["items"]], ["event-run", "event-run"])


# ---------------------------------------------------------------------------
# Case 4: state/verdict/liveness/pause/coverage semantics.
# ---------------------------------------------------------------------------
class Case4StateSemanticsTest(ObserverTestBase):
    def test_model_select_only_shows_selection(self) -> None:
        self.add_run("select-run", state="MODEL_SELECTED", current_sha=SHA_A)
        self.add_attempt("select-run", "model_select", status="ok", profile_id="p1", model="m1")
        item = self.reader().get_run("lagrangian", "select-run")["item"]
        self.assertEqual(item["selection"]["stage"], "model_select")
        self.assertEqual(item["selection"]["state"], "selected")
        self.assertEqual(item["selection"]["model"], "m1")
        self.assertIsNone(item["execution"])
        self.assertIsNone(item["verdict"])

    def test_verify_attempt_shows_actual_model_status_and_separate_verdict(self) -> None:
        self.add_run(
            "verify-run",
            state="VERIFYING",
            owner_pid=os.getpid(),
            heartbeat_at=NOW - 10,
            current_sha=SHA_A,
        )
        self.add_attempt(
            "verify-run",
            "verify:spec",
            attempt=2,
            status="ok",
            executor="opencode",
            profile_id="reviewer",
            model="deepseek",
            finished_at=None,
            result={"verdict": "blocked", "checked_sha": SHA_A},
        )
        self.add_event("verify-run", "EXECUTING", "VERIFYING")
        item = self.reader().get_run("lagrangian", "verify-run")["item"]
        self.assertEqual(item["execution"]["stage"], "verify:spec")
        self.assertEqual(item["execution"]["model"], "deepseek")
        self.assertEqual(item["execution"]["status"], "ok")
        self.assertEqual(item["verdict"]["verdict"], "blocked")
        self.assertNotEqual(item["execution"]["status"], item["verdict"]["verdict"])
        self.assertEqual(item["liveness"], "running")

    def test_closed_attempt_is_historical(self) -> None:
        self.add_run("closed-run", state="BLOCKED", current_sha=SHA_A)
        self.add_attempt("closed-run", "exec", status="failed", finished_at=2_000)
        item = self.reader().get_run("lagrangian", "closed-run")["item"]
        self.assertEqual(item["liveness"], "historical")
        self.assertEqual(item["state"], "BLOCKED")
        self.assertEqual(item["execution"]["status"], "failed")

    def test_deliver_attempts_are_projected_and_match_active_states(self) -> None:
        self.add_run("delivery", state="DELIVER_SYNC", owner_pid=os.getpid(), heartbeat_at=NOW)
        steps = ["deliver_sync", "deliver_push", "deliver_publish"]
        for index, step in enumerate(steps):
            self.update_run("delivery", state=step.upper())
            self.add_attempt("delivery", step, executor="omb-runner", finished_at=None)
            item = self.reader().get_run("lagrangian", "delivery")["item"]
            self.assertEqual(item["execution"]["stage"], step)
            self.assertEqual([a["stage"] for a in item["attempts"]], steps[:index + 1])

    def test_dead_owner_is_stale_and_bad_heartbeat_is_unknown(self) -> None:
        dead_pid = 2_147_483_647
        self.add_run(
            "stale-run",
            state="EXECUTING",
            owner_pid=dead_pid,
            heartbeat_at=NOW,
            current_sha=SHA_A,
        )
        self.add_attempt("stale-run", "exec", finished_at=None)
        stale = self.reader().get_run("lagrangian", "stale-run")["item"]
        self.assertEqual(stale["liveness"], "stale")

        cases = (
            ("no-heartbeat", os.getpid(), None),
            ("old-heartbeat", os.getpid(), NOW - 301),
            ("no-owner", None, NOW),
        )
        for run_id, pid, heartbeat in cases:
            with self.subTest(run_id=run_id):
                self.add_run(
                    run_id,
                    state="EXECUTING",
                    owner_pid=pid,
                    heartbeat_at=heartbeat,
                    current_sha=SHA_A,
                )
                self.add_attempt(run_id, "exec", finished_at=None)
                item = self.reader().get_run("lagrangian", run_id)["item"]
                self.assertEqual(item["liveness"], "unknown")

    def test_running_requires_matching_open_attempt(self) -> None:
        self.add_run(
            "running-run",
            state="EXECUTING",
            owner_pid=os.getpid(),
            heartbeat_at=NOW - 5,
            current_sha=SHA_A,
        )
        self.add_attempt("running-run", "exec", finished_at=None)
        self.assertEqual(
            self.reader().get_run("lagrangian", "running-run")["item"]["liveness"],
            "running",
        )

        self.add_run(
            "mismatch-run",
            state="EXECUTING",
            owner_pid=os.getpid(),
            heartbeat_at=NOW - 5,
            current_sha=SHA_A,
        )
        self.add_attempt("mismatch-run", "model_select", status="ok")
        self.assertEqual(
            self.reader().get_run("lagrangian", "mismatch-run")["item"]["liveness"],
            "unknown",
        )

    def test_pause_kinds_and_actions_are_distinguished(self) -> None:
        cases = (
            ("preflight", "preflight_recheck_required", "PAUSED_APPROVAL", "authorization", True, "confirm_preflight_recheck"),
            ("prepush", "prepush_checks_incomplete", "PAUSED_APPROVAL", "authorization", True, "retry_prepush_checks"),
            ("spot", "spot_budget_approval", "PAUSED_APPROVAL", "authorization", True, "approve_spot_budget"),
            ("quota-spot", "spot_budget_approval", "PAUSED_QUOTA", "authorization", False, None),
            ("quota-run", "quota_exhausted", "PAUSED_QUOTA", "quota", False, None),
            ("resource-run", "resource_conflict", "PAUSED_APPROVAL", "resource", False, None),
            ("input-run", "needs_input", "PAUSED_APPROVAL", "input", False, None),
            (
                "external-run",
                "awaiting_external_verification",
                "PAUSED_APPROVAL",
                "external",
                False,
                None,
            ),
            (
                "approval-run",
                "needs_approval",
                "PAUSED_APPROVAL",
                "authorization",
                True,
                "approve_run",
            ),
            (
                "live-gui-run",
                "awaiting_live_gui_authorization",
                "PAUSED_APPROVAL",
                "authorization",
                True,
                "authorize_live_gui",
            ),
        )
        for run_id, reason, state, kind, actionable, action in cases:
            with self.subTest(run_id=run_id):
                self.paused_run(run_id, reason=reason, state=state)
                pause = self.reader().get_run("lagrangian", run_id)["item"]["pause"]
                self.assertEqual(pause["kind"], kind)
                self.assertEqual(pause["actionable"], actionable)
                self.assertEqual(pause["action"], action)

    def test_done_reports_recorded_sha_and_coverage_without_inferring_pass(self) -> None:
        context = {
            "verification_roles": ["spec", "code_test"],
            "verification_results": {
                "spec": {"verdict": "pass", "checked_sha": SHA_A},
            },
            "gate_summary": {"passed": True, "failures": []},
        }
        self.add_run("done-run", state="DONE", current_sha=SHA_A, context=context)
        self.add_attempt("done-run", "gate", status="ok", result=context["gate_summary"])
        item = self.reader().get_run("lagrangian", "done-run")["item"]
        self.assertEqual(item["recorded_sha"], SHA_A)
        self.assertEqual(item["coverage"]["verdicts"], {"spec": "pass"})
        self.assertEqual(item["coverage"]["missing_verdicts"], ["code_test"])
        self.assertFalse(item["coverage"]["complete"])
        self.assertTrue(item["gate_passed"])
        self.assertNotIn("code_test", item["coverage"]["verdicts"])

    def test_done_does_not_count_a_verdict_from_another_sha(self) -> None:
        context = {
            "verification_roles": ["spec"],
            "verification_results": {
                "spec": {"verdict": "pass", "checked_sha": SHA_B},
            },
        }
        self.add_run("stale-done", state="DONE", current_sha=SHA_A, context=context)
        item = self.reader().get_run("lagrangian", "stale-done")["item"]
        self.assertEqual(item["recorded_sha"], SHA_A)
        self.assertEqual(item["coverage"]["verdicts"], {})
        self.assertEqual(item["coverage"]["missing_verdicts"], ["spec"])
        self.assertFalse(item["coverage"]["complete"])

    def test_raw_fields_retries_and_times_are_preserved(self) -> None:
        self.add_run(
            "raw-run",
            state="PAUSED_QUOTA",
            pause_reason="quota_exhausted",
            retry_count=2,
            max_retries=3,
            resume_after=9_999,
            created_at=500,
            updated_at=900,
            current_sha=SHA_A,
        )
        item = self.reader().get_run("lagrangian", "raw-run")["item"]
        self.assertEqual(item["state"], "PAUSED_QUOTA")
        self.assertEqual(item["retry_count"], 2)
        self.assertEqual(item["max_retries"], 3)
        self.assertEqual(item["created_at"], 500)
        self.assertEqual(item["updated_at"], 900)
        self.assertEqual(item["candidate_sha"], SHA_A)

    def test_blocked_failed_and_cancelled_states_are_preserved(self) -> None:
        for state in ("BLOCKED", "FAILED", "CANCELLED"):
            with self.subTest(state=state):
                run_id = f"{state.lower()}-run"
                self.add_run(run_id, state=state, current_sha=SHA_A)
                item = self.reader().get_run("lagrangian", run_id)["item"]
                self.assertEqual(item["state"], state)
                self.assertEqual(item["liveness"], "historical")

    def test_interrupted_delivery_exposes_only_matching_stage_and_generation(self) -> None:
        note = dict(generation=3, stage="VERIFYING", state="stopping", at=NOW,
                    pending_remote=False, completed=False, remaining_groups=1)
        for i, changes in enumerate(({}, {"stage": "EXECUTING"}, {"generation": 2},
                                     {"generation": True}, {"remaining_groups": -1})):
            run_id = f"interrupted-{i}"
            self.add_run(run_id, state="VERIFYING", current_sha=SHA_A,
                         context=dict(deliver_mode=True, delivery_generation=3,
                                      delivery_interruption={**note, **changes, "private": "hidden"}))
            item = self.reader().get_run("lagrangian", run_id)["item"]
            if not changes:
                self.assertEqual(item["liveness"], "stale")
                self.assertEqual(item["delivery_interruption"], note)
            else:
                self.assertNotIn("delivery_interruption", item)

    def test_delivery_attempts_are_visible_only_in_their_own_stage(self) -> None:
        stages = {"DELIVER_SYNC": "deliver_sync", "DELIVER_PREPUSH": "deliver_prepush",
                  "VERIFYING": "trusted_review", "DELIVER_PUBLISH": "deliver_publish"}
        for state, step in stages.items():
            self.assertIsNotNone(reader_mod.STEP_RE.fullmatch(step))
            for other in stages:
                self.assertEqual(reader_mod.Reader._attempt_matches_state(other, step), state == other)
        self.assertIsNone(reader_mod.STEP_RE.fullmatch("deliver_prepush:arbitrary"))

    def test_schema_constants_match_the_runner_store(self) -> None:
        from omb_runner import store as runner_store

        self.assertEqual(reader_mod.ACTIVE_STATES, runner_store.ACTIVE_STATES)
        self.assertEqual(reader_mod.PAUSED_STATES, runner_store.PAUSED_STATES)
        self.assertEqual(reader_mod.TERMINAL_STATES, runner_store.TERMINAL_STATES)
        self.assertEqual(
            reader_mod.RUN_STATES,
            set(runner_store.ALLOWED_TRANSITIONS) | runner_store.TERMINAL_STATES,
        )


# ---------------------------------------------------------------------------
# Case 5: Paged Reader replay, Studio live GUI, Flow protected specs.
# ---------------------------------------------------------------------------
class Case5ReplayTest(ObserverTestBase):
    def test_paged_reader_transitions_5636_5637_5638(self) -> None:
        self.add_run("paged-run-5636", state="MODEL_SELECTED", current_sha=SHA_A)
        self.add_attempt("paged-run-5636", "model_select", status="ok", model="selected-model")
        self.add_event("paged-run-5636", "INIT", "MODEL_SELECTED", at=5_636)

        self.add_run(
            "paged-run-5637",
            state="EXECUTING",
            owner_pid=os.getpid(),
            heartbeat_at=NOW - 5,
            current_sha=SHA_A,
        )
        self.add_attempt("paged-run-5637", "exec", finished_at=None, model="actual-model")
        self.add_event("paged-run-5637", "MODEL_SELECTED", "EXECUTING", at=5_637)

        attempt_id = self.add_attempt(
            "paged-run-5638",
            "exec",
            status="timed_out",
            exit_code=124,
            finished_at=5_638,
            model="actual-model",
        )
        self.add_run("paged-run-5638", state="BLOCKED", current_sha=SHA_A)
        self.add_event(
            "paged-run-5638",
            "EXECUTING",
            "BLOCKED",
            at=5_638,
            reason="cli_timeout_expired",
            attempt_id=attempt_id,
        )

        page = self.reader().list_events("lagrangian")
        self.assertEqual(
            [(item["run_id"], item["to_state"]) for item in page["items"]],
            [
                ("paged-run-5636", "MODEL_SELECTED"),
                ("paged-run-5637", "EXECUTING"),
                ("paged-run-5638", "BLOCKED"),
            ],
        )
        selected = self.reader().get_run("lagrangian", "paged-run-5636")["item"]
        self.assertEqual(selected["selection"]["state"], "selected")
        self.assertIsNone(selected["execution"])
        executing = self.reader().get_run("lagrangian", "paged-run-5637")["item"]
        self.assertEqual(executing["liveness"], "running")
        self.assertEqual(executing["execution"]["model"], "actual-model")
        blocked = self.reader().get_run("lagrangian", "paged-run-5638")["item"]
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["liveness"], "historical")
        self.assertEqual(blocked["execution"]["status"], "timed_out")

    def _studio_view(self) -> dict:
        self.add_run(
            "studio-run",
            state="PAUSED_APPROVAL",
            pause_reason="awaiting_live_gui_authorization",
            current_sha=SHA_A,
            context={
                "gui_background_completed": True,
                "gui_background_results_path": "/tmp/secret-results.json",
                "gui_deferred_cases": ["case-1", "case-2"],
                "live_gui_authorized": False,
            },
        )
        self.add_attempt(
            "studio-run",
            "verify:gui-background",
            status="ok",
            result={"verdict": "blocked", "checked_sha": SHA_A},
        )
        self.add_event(
            "studio-run",
            "VERIFYING",
            "PAUSED_APPROVAL",
            reason="awaiting_live_gui_authorization",
        )
        return self.reader().get_run("lagrangian", "studio-run")

    def test_studio_pending_live_gui_never_claims_gui_pass(self) -> None:
        view = self._studio_view()
        pause = view["item"]["pause"]
        self.assertEqual(pause["action"], "authorize_live_gui")
        self.assertTrue(pause["actionable"])
        gui = pause["gui"]
        self.assertEqual(gui["background_status"], "ok")
        self.assertEqual(gui["background_verdict"], "blocked")
        self.assertTrue(gui["pending_real_screen_permission"])
        self.assertTrue(gui["may_change_foreground_focus"])
        self.assertFalse(gui["gui_pass"])
        self.assertNotIn("/tmp/secret-results.json", json.dumps(view))

        evidence = Evidence("studio-run", pause["occurrence"], SHA_A, NOW)
        decision = evaluate_notification(view, evidence, now=NOW)
        self.assertTrue(decision["display"])
        self.assertEqual(decision["action"], "authorize_live_gui")
        self.assertTrue(decision["may_change_foreground_focus"])
        self.assertTrue(decision["requires_real_screen_permission"])
        self.assertFalse(decision["gui_pass"])
        self.assertFalse(decision["real_wake_claimed"])
        suppressed = evaluate_notification(view, None, now=NOW)
        self.assertFalse(suppressed["display"])
        self.assertEqual(suppressed["reason"], "missing_evidence")

    def _flow_view(self) -> dict:
        self.add_run(
            "flow-run",
            state="PAUSED_APPROVAL",
            pause_reason="spec_change_requires_approval",
            current_sha=SHA_A,
            context={
                "pending_spec_approval": {
                    "paths": ["openspec/specs/secret.md"],
                    "sha": SHA_A,
                    "fingerprint": FP_F,
                },
            },
        )
        attempt_id = self.add_attempt(
            "flow-run",
            "gate",
            status="paused",
            result={"passed": False},
        )
        self.add_event(
            "flow-run",
            "GATING",
            "PAUSED_APPROVAL",
            reason="spec_change_requires_approval",
            attempt_id=attempt_id,
        )
        return self.reader().get_run("lagrangian", "flow-run")

    def test_trusted_worker_spec_pause_requires_matching_parent_and_preview(self):
        from dispatch import current_hint

        merge = {"candidate_sha": SHA_A}
        preview = {"merge_candidate": merge, "verification_plan": {"stage": "merge"}}
        check = {"decision": "requires_approval", "approved": False,
                 "paths": ["private-spec.md"], "fingerprint": FP_F}
        reason = "spec_change_requires_approval"
        result = dict(preview, run_id="worker", state="PAUSED_APPROVAL", pause_reason=reason,
                      current_sha=SHA_A, base_sha=SHA_A, repo_root=self.root,
                      gate_summary={"checks": {"protected_spec_paths": check}})
        ctx = dict(deliver_mode=True, pending_approval_step="VERIFYING", merge_candidate=merge,
                   trusted_preview=preview, trusted_paused_run="worker", trusted_exit_code=11,
                   trusted_result=result)
        self.paused_run("parent", reason=reason, context=ctx)
        reader = self.reader()
        view = reader.get_run("lagrangian", "parent")
        self.assertNotIn("private-spec.md", json.dumps(view))
        self.assertNotIn(self.root, json.dumps(view))
        self.assertIsNotNone(current_hint(reader, view["item"]))
        self.assertEqual(view["item"]["pause"]["pending_spec"]["fingerprint"], FP_F)
        for change in (dict(run_id="different"), dict(repo_root="other"), dict(current_sha=SHA_B),
                       dict(base_sha=SHA_B), dict(state="DONE"), dict(verification_plan={}),
                       dict(gate_summary=[]), dict(gate_summary={"checks": None})):
            with self.subTest(change=change):
                self.update_run("parent", context=dict(ctx, trusted_result=dict(result, **change)))
                stale = reader.get_run("lagrangian", "parent")
                self.assertIsNone(current_hint(reader, stale["item"]))

    def test_flow_protected_spec_requires_matching_current_evidence(self) -> None:
        view = self._flow_view()
        pause = view["item"]["pause"]
        self.assertEqual(pause["action"], "approve_spec_change")
        self.assertEqual(pause["pending_spec"]["sha"], SHA_A)
        self.assertEqual(pause["pending_spec"]["fingerprint"], FP_F)
        occurrence = pause["occurrence"]

        cases = (
            ("missing", None, "missing_evidence"),
            (
                "pm-candidate-b",
                Evidence("flow-run", occurrence, SHA_B, NOW, FP_F),
                "candidate_mismatch",
            ),
            (
                "stale",
                Evidence("flow-run", occurrence, SHA_A, NOW - 121, FP_F),
                "stale_evidence",
            ),
            (
                "future",
                Evidence("flow-run", occurrence, SHA_A, NOW + 1, FP_F),
                "future_evidence",
            ),
            (
                "wrong-fingerprint",
                Evidence("flow-run", occurrence, SHA_A, NOW, FP_G),
                "fingerprint_mismatch",
            ),
            (
                "missing-fingerprint",
                Evidence("flow-run", occurrence, SHA_A, NOW, None),
                "missing_fingerprint",
            ),
            (
                "wrong-occurrence",
                Evidence("flow-run", occurrence + 1, SHA_A, NOW, FP_F),
                "stale_occurrence",
            ),
        )
        for label, evidence, reason in cases:
            with self.subTest(label=label):
                decision = evaluate_notification(view, evidence, now=NOW)
                self.assertFalse(decision["display"])
                self.assertEqual(decision["reason"], reason)

        matching = Evidence("flow-run", occurrence, SHA_A, NOW, FP_F)
        decision = evaluate_notification(view, matching, now=NOW)
        self.assertTrue(decision["display"])
        self.assertEqual(decision["action"], "approve_spec_change")
        self.assertFalse(decision["gui_pass"])

    def test_pm_text_is_not_a_parameter_and_closed_runs_suppress(self) -> None:
        view = self._flow_view()
        occurrence = view["item"]["pause"]["occurrence"]
        evidence = Evidence("flow-run", occurrence, SHA_A, NOW, FP_F)
        with self.assertRaises(TypeError):
            evaluate_notification(view, evidence, now=NOW, pm_text="approved")
        cancelled = self.reader().get_run("lagrangian", "flow-run")
        self.update_run("flow-run", state="CANCELLED", pause_reason=None)
        cancelled = self.reader().get_run("lagrangian", "flow-run")
        decision = evaluate_notification(cancelled, evidence, now=NOW)
        self.assertFalse(decision["display"])
        self.assertEqual(decision["reason"], "not_paused")


# ---------------------------------------------------------------------------
# Case 6: shadow evaluator dedupe, receipt/refetch, restart, closure.
# ---------------------------------------------------------------------------
class Case6ShadowEvaluatorTest(ObserverTestBase):
    def store(self, *, clock: FakeClock | None = None) -> ShadowStore:
        store = ShadowStore(self.tmpdir / "shadow.db", time_fn=(clock or self.clock).time)
        self.addCleanup(store.close)
        return store

    def _evidence(self, run_id: str, view: dict, *, sha: str = SHA_A, fp: str | None = None) -> Evidence:
        pause = view["item"]["pause"]
        return Evidence(run_id, pause["occurrence"], sha, NOW, fp, generation=view["source"]["generation"])

    def test_dedupe_only_after_acknowledgement_and_across_restart(self) -> None:
        self.paused_run("dedupe-run")
        view = self.reader().get_run("lagrangian", "dedupe-run")
        evidence = self._evidence("dedupe-run", view)
        store = self.store()

        first = store.deliver(view, evidence, now=NOW)
        retry = store.deliver(view, evidence, now=NOW)
        self.assertTrue(first["display"])
        self.assertTrue(retry["display"])
        self.assertEqual(first["display_id"], retry["display_id"])
        self.assertEqual(len(store.rows_for_run("dedupe-run")), 1)

        ack = store.acknowledge(first["display_id"], now=NOW)
        self.assertEqual(ack["ack"], "recorded")
        self.assertEqual(store.get(first["display_id"])["source_generation"], "gen-1")
        self.assertEqual(
            store.acknowledge(first["display_id"], now=NOW)["ack"], "duplicate"
        )
        after_ack = store.deliver(view, evidence, now=NOW)
        self.assertFalse(after_ack["display"])
        self.assertEqual(after_ack["reason"], "duplicate")
        self.assertEqual(after_ack["display_id"], first["display_id"])
        self.assertEqual(len(store.rows_for_run("dedupe-run")), 1)

        store.close()
        restarted = self.store()
        persisted = restarted.deliver(view, evidence, now=NOW)
        self.assertFalse(persisted["display"])
        self.assertEqual(persisted["reason"], "duplicate")
        self.assertEqual(restarted.acknowledge(first["display_id"], now=NOW)["ack"], "duplicate")

    def test_receipt_and_refetch_are_separate_milestones(self) -> None:
        self.paused_run("milestone-run")
        view = self.reader().get_run("lagrangian", "milestone-run")
        evidence = self._evidence("milestone-run", view)
        store = self.store()
        unauthorized = store.deliver(
            view, evidence, now=NOW, recipient="project-manager"
        )
        self.assertFalse(unauthorized["display"])
        self.assertEqual(unauthorized["reason"], "unauthorized_recipient")
        self.assertEqual(store.rows_for_run("milestone-run"), [])
        decision = store.deliver(view, evidence, now=NOW)
        with self.assertRaises(ObserverError) as ctx:
            store.record_receipt(decision["display_id"], now=NOW)
        self.assertEqual(code_of(ctx.exception), "not_acknowledged")
        with self.assertRaises(ObserverError) as ctx:
            store.refetch(decision["display_id"], view, now=NOW)
        self.assertEqual(code_of(ctx.exception), "not_acknowledged")

        store.acknowledge(decision["display_id"], now=NOW)
        receipt = store.record_receipt(decision["display_id"], now=NOW + 1)
        self.assertEqual(receipt["receipt"], "recorded")
        row = store.get(decision["display_id"])
        self.assertEqual(row["receipt_at"], NOW + 1)
        self.assertIsNone(row["refetched_at"])
        refetched = store.refetch(decision["display_id"], view, evidence=evidence, now=NOW + 2)
        self.assertEqual(refetched["state"], "refetched")
        repeated = store.refetch(decision["display_id"], view, evidence=evidence, now=NOW + 3)
        self.assertEqual(repeated, refetched)
        row = store.get(decision["display_id"])
        self.assertEqual(row["receipt_at"], NOW + 1)
        self.assertEqual(row["refetched_at"], NOW + 2)

    def test_newer_occurrence_supersedes_and_out_of_order_is_stale(self) -> None:
        self.add_run("order-run", state="PAUSED_APPROVAL", pause_reason="needs_approval")
        first_seq = self.add_event("order-run", "EXECUTING", "PAUSED_APPROVAL")
        view_old = self.reader().get_run("lagrangian", "order-run")
        second_seq = self.add_event("order-run", "PAUSED_APPROVAL", "PAUSED_APPROVAL")
        view_new = self.reader().get_run("lagrangian", "order-run")
        store = self.store()

        old_decision = store.deliver(view_old, self._evidence("order-run", view_old), now=NOW)
        store.acknowledge(old_decision["display_id"], now=NOW)
        new_decision = store.deliver(view_new, self._evidence("order-run", view_new), now=NOW + 1)
        self.assertTrue(new_decision["display"])
        self.assertNotEqual(old_decision["display_id"], new_decision["display_id"])
        self.assertEqual(store.get(old_decision["display_id"])["close_reason"], "superseded")

        self.add_run("reverse-run", state="PAUSED_APPROVAL", pause_reason="needs_approval")
        self.add_event("reverse-run", "EXECUTING", "PAUSED_APPROVAL")
        older = self.reader().get_run("lagrangian", "reverse-run")
        self.add_event("reverse-run", "PAUSED_APPROVAL", "PAUSED_APPROVAL")
        newer = self.reader().get_run("lagrangian", "reverse-run")
        newest_decision = store.deliver(
            newer, self._evidence("reverse-run", newer), now=NOW
        )
        stale = store.deliver(older, self._evidence("reverse-run", older), now=NOW)
        self.assertTrue(newest_decision["display"])
        self.assertFalse(stale["display"])
        self.assertEqual(stale["reason"], "stale_occurrence")

    def test_cancel_expiry_and_changed_evidence_close_requests(self) -> None:
        self.paused_run("close-run")
        view = self.reader().get_run("lagrangian", "close-run")
        evidence = self._evidence("close-run", view)

        store = self.store()
        decision = store.deliver(view, evidence, now=NOW)
        store.acknowledge(decision["display_id"], now=NOW)
        self.update_run(
            "close-run",
            state="CANCELLED",
            pause_reason=None,
        )
        cancelled_view = self.reader().get_run("lagrangian", "close-run")
        cancelled = store.refetch(decision["display_id"], cancelled_view, now=NOW + 1)
        self.assertEqual(cancelled["state"], "closed")
        self.assertEqual(cancelled["close_reason"], "not_paused")

        self.paused_run("expire-run")
        expire_view = self.reader().get_run("lagrangian", "expire-run")
        expire_decision = store.deliver(
            expire_view, self._evidence("expire-run", expire_view), now=NOW
        )
        store.acknowledge(expire_decision["display_id"], now=NOW)
        expired = store.refetch(
            expire_decision["display_id"], expire_view, now=NOW + 301
        )
        self.assertEqual(expired["close_reason"], "expired")

        context = {
            "pending_spec_approval": {
                "paths": ["openspec/specs/x.md"],
                "sha": SHA_A,
                "fingerprint": FP_F,
            }
        }
        self.paused_run(
            "evidence-run",
            reason="spec_change_requires_approval",
            current_sha=SHA_A,
            context=context,
        )
        evidence_view = self.reader().get_run("lagrangian", "evidence-run")
        old = store.deliver(
            evidence_view, self._evidence("evidence-run", evidence_view, fp=FP_F), now=NOW
        )
        store.acknowledge(old["display_id"], now=NOW)
        context["pending_spec_approval"]["sha"] = SHA_B
        self.update_run(
            "evidence-run",
            current_sha=SHA_B,
            context=context,
        )
        changed_view = self.reader().get_run("lagrangian", "evidence-run")
        new = store.deliver(
            changed_view,
            Evidence(
                "evidence-run",
                changed_view["item"]["pause"]["occurrence"],
                SHA_B,
                NOW + 1,
                FP_F,
            ),
            now=NOW + 1,
        )
        self.assertFalse(new["display"])
        self.assertEqual(old["display_id"], new["display_id"])
        old_row = store.get(old["display_id"])
        self.assertEqual(old_row["state"], "closed")
        self.assertEqual(old_row["close_reason"], "candidate_changed")

        # Returning to the earlier evidence reuses the one identity instead of
        # failing a unique key and instead of minting a second identity.
        context["pending_spec_approval"]["sha"] = SHA_A
        self.update_run("evidence-run", current_sha=SHA_A, context=context)
        back_view = self.reader().get_run("lagrangian", "evidence-run")
        back = store.deliver(
            back_view,
            Evidence(
                "evidence-run",
                back_view["item"]["pause"]["occurrence"],
                SHA_A,
                NOW + 2,
                FP_F,
            ),
            now=NOW + 2,
        )
        self.assertFalse(back["display"])
        self.assertEqual(back["display_id"], old["display_id"])
        self.assertEqual(store.get(old["display_id"])["state"], "closed")
        self.assertEqual(store.get(old["display_id"])["acknowledged_at"], NOW)

    def test_source_replacement_is_generation_bound(self) -> None:
        self.paused_run("replace-run")
        view = self.reader().get_run("lagrangian", "replace-run")
        store = self.store()
        decision = store.deliver(view, self._evidence("replace-run", view), now=NOW)
        store.acknowledge(decision["display_id"], now=NOW)
        closed = store.replace_source("gen-2", now=NOW + 1)
        self.assertEqual(closed, 1)
        self.assertEqual(store.get(decision["display_id"])["close_reason"], "source_replaced")

        gen2_config = ObserverConfig(
            db_path=self.db,
            project_root=self.root,
            project="lagrangian",
            source_generation="gen-2",
            cursor_secret=b"k" * 32,
        )
        gen2_view = self.reader(config=gen2_config).get_run("lagrangian", "replace-run")
        replacement = store.deliver(
            gen2_view, self._evidence("replace-run", gen2_view), now=NOW + 2
        )
        self.assertTrue(replacement["display"])
        self.assertNotEqual(replacement["display_id"], decision["display_id"])

    def test_historical_only_transition_does_not_reconstruct_sha(self) -> None:
        self.add_run("history-run", state="BLOCKED", current_sha=SHA_A)
        self.add_event("history-run", "INIT", "BLOCKED", at=200, reason="blocked_early")
        view = self.reader().get_run("lagrangian", "history-run")
        store = self.store()
        decision = store.deliver(view, None, now=NOW)
        self.assertFalse(decision["display"])
        self.assertEqual(decision["reason"], "historical")
        rows = store.rows_for_run("history-run")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["occurrence"], view["item"]["last_event"]["seq"])
        self.assertIsNone(rows[0]["candidate_sha"])
        self.assertEqual(rows[0]["resolution"], "historical")

        self.update_run("history-run", current_sha=SHA_C)
        changed = self.reader().get_run("lagrangian", "history-run")
        store.deliver(changed, None, now=NOW + 1)
        rows = store.rows_for_run("history-run")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["candidate_sha"])
        self.assertEqual(rows[0]["state"], "historical")
        self.assertEqual(rows[0]["resolution"], "historical")

    def test_observe_rechecks_latest_run_and_cancel_closes_pending(self) -> None:
        self.paused_run("recheck-run")
        view = self.reader().get_run("lagrangian", "recheck-run")
        provider = events_mod.StaticEvidenceProvider()
        provider.set(self._evidence("recheck-run", view))
        store = self.store()
        evaluator = ShadowEvaluator(
            self.reader(), store, provider, time_fn=self.clock.time
        )
        first = evaluator.observe("lagrangian")
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0]["display"])
        display_id = first[0]["display_id"]

        self.update_run("recheck-run", state="CANCELLED", pause_reason=None)
        second = evaluator.observe("lagrangian")
        self.assertEqual(len(second), 1)
        self.assertFalse(second[0]["display"])
        self.assertEqual(second[0]["reason"], "historical")
        self.assertTrue(second[0]["historical"])
        self.assertFalse(second[0]["real_wake_claimed"])
        self.assertFalse(second[0]["gui_pass"])
        self.assertIsNone(second[0]["candidate_sha"])
        self.assertEqual(store.get(display_id)["close_reason"], "not_paused")

    def test_out_of_order_observe_after_ack_and_crash_restart(self) -> None:
        self.paused_run("observe-a")
        self.paused_run("observe-b")
        first_event = self.reader().list_events("lagrangian", limit=100)["items"][0]
        views = {
            "observe-a": self.reader().get_run("lagrangian", "observe-a"),
            "observe-b": self.reader().get_run("lagrangian", "observe-b"),
        }
        provider = events_mod.StaticEvidenceProvider()
        for run_id, view in views.items():
            provider.set(self._evidence(run_id, view))
        evaluator = ShadowEvaluator(
            self.reader(), self.store(), provider, time_fn=self.clock.time
        )
        decisions = evaluator.observe("lagrangian")
        self.assertEqual(len(decisions), 2)
        displayed = [item for item in decisions if item["display"]]
        self.assertEqual(len(displayed), 2)
        repeated = evaluator.observe("lagrangian")
        self.assertEqual(
            [item["display_id"] for item in repeated],
            [item["display_id"] for item in decisions],
        )
        self.assertEqual(evaluator.store.last_acknowledged_cursor("gen-1"), 0)

        evaluator.acknowledge(displayed[0]["display_id"])
        cursor = evaluator.store.last_acknowledged_cursor("gen-1")
        self.assertGreaterEqual(cursor, first_event["seq"])
        after_ack = evaluator.observe("lagrangian")
        self.assertEqual(len(after_ack), 1)
        evaluator.acknowledge(displayed[1]["display_id"])
        self.assertEqual(evaluator.observe("lagrangian"), [])

        # Crash/restart: dedupe and the acknowledged cursor persist.
        store = self.store()
        restarted = ShadowEvaluator(self.reader(), store, provider, time_fn=self.clock.time)
        self.assertEqual(restarted.observe("lagrangian"), [])


# ---------------------------------------------------------------------------
# Case 7: documented operator surface, test command and diff hygiene.
# ---------------------------------------------------------------------------
class Case7RepositoryContractTest(ObserverTestBase):
    def test_readme_documents_operator_surface_and_shadow_limits(self) -> None:
        text = (PACKAGE_ROOT / "README.md").read_text(encoding="utf-8")
        lowered = text.lower()
        for needle in (
            "--db",
            "--project-root",
            "--source-generation",
            "--cursor-secret-file",
            "25",
            "100",
            "2 seconds",
            "15 minutes",
            "shadow-only",
            "no real wake",
            "did not modify",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle.lower(), lowered)

    def test_git_diff_check_passes(self) -> None:
        # Merge preflight mounts only the candidate tree. Stage its delivered
        # sources in a temporary index so this also checks a clean checkout
        # without depending on the host worktree's private Git directory.
        repo = self.tmpdir / "hygiene"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        git = ["git", "--git-dir", str(repo / ".git"), "--work-tree", str(REPO_ROOT)]
        paths = [str(p.relative_to(REPO_ROOT)) for p in sorted(PACKAGE_ROOT.rglob("*"))
                 if p.is_file() and p.suffix in {".md", ".py"}]
        subprocess.run([*git, "add", "--", *paths], cwd=REPO_ROOT, check=True)
        proc = subprocess.run(
            [*git, "diff", "--cached", "--check"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
