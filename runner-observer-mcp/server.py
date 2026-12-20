"""Stdio MCP server exposing exactly three read-only observer tools.

Startup configuration is trusted and comes only from arguments/environment.
Callers cannot override the principal, database path, project root, source
generation or cursor secret.  The server performs no networking, writes no
runner data and launches no subprocesses.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, BinaryIO, TextIO

from mcp_stdio import request_frames
from reader import (
    MAX_PAGE_SIZE,
    MAX_RUN_ID_LENGTH,
    RUN_STATES,
    ObserverConfig,
    ObserverError,
    Reader,
)

SERVER_NAME = "runner-observer-mcp"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOLS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
MAX_REQUEST_BYTES = 1024 * 1024

TOOL_NAMES = ("list_runs", "get_run", "list_events")

LIST_RUNS_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["project"],
    "properties": {
        "project": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
            "description": "Pinned project label from server startup configuration.",
        },
        "state": {
            "type": "string",
            "enum": sorted(RUN_STATES),
            "description": "Optional exact run state filter.",
        },
        "cursor": {
            "type": "string",
            "maxLength": 8192,
            "description": "Opaque next_cursor from a previous list_runs page.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "description": "Page size. Default 25; values above 100 are clamped to 100.",
        },
    },
}

GET_RUN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["run_id"],
    "properties": {
        "run_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_RUN_ID_LENGTH,
            "description": "Run identifier inside the pinned project.",
        },
    },
}

LIST_EVENTS_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["project"],
    "properties": {
        "project": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
            "description": "Pinned project label from server startup configuration.",
        },
        "after": {
            "description": "Opaque scoped event cursor.",
            "type": "string",
            "maxLength": 8192,
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "description": "Page size. Default 25; values above 100 are clamped to 100.",
        },
    },
}

TOOLS = [
    {
        "name": "list_runs",
        "description": "List scoped runs in a stable snapshot, newest first, with an opaque cursor.",
        "inputSchema": LIST_RUNS_SCHEMA,
    },
    {
        "name": "get_run",
        "description": "Get one scoped run with allowlisted fields and separate verdict/coverage.",
        "inputSchema": GET_RUN_SCHEMA,
    },
    {
        "name": "list_events",
        "description": "List scoped transition events by sequence with a resumable cursor.",
        "inputSchema": LIST_EVENTS_SCHEMA,
    },
]

TOOL_ARGUMENTS = {
    "list_runs": frozenset({"project", "state", "cursor", "limit"}),
    "get_run": frozenset({"run_id"}),
    "list_events": frozenset({"project", "after", "limit"}),
}


def _error(request_id: Any, code: int, message: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def rpc_envelope(message: Any) -> tuple[dict | None, dict | None]:
    """Return validated parameters or an immediate error/no-response notification."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return None, _error(None, -32600, "invalid_request")
    has_id = "id" in message
    request_id = message.get("id")
    if has_id and type(request_id) not in (int, str):
        return None, _error(None, -32600, "invalid_request")
    if isinstance(request_id, str):
        try:
            request_id.encode("utf-8")
        except UnicodeEncodeError:
            return None, _error(None, -32600, "invalid_request")
    method = message.get("method")
    if not isinstance(method, str):
        return None, _error(request_id, -32600, "invalid_request")
    if not has_id:
        # Notifications never receive a response.
        return None, None
    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return None, _error(request_id, -32602, "invalid_params")
    return params, None


class RpcServer:
    """JSON-RPC message handler (transport independent for tests)."""

    def __init__(self, config: ObserverConfig, *, reader: Reader | None = None):
        self.config = config
        self.reader = reader or Reader(config)
        self._initialized = False

    def handle(self, message: Any, *, deadline=None) -> dict | None:
        params, reply = rpc_envelope(message)
        if params is None:
            return reply
        method = message["method"]
        request_id = message["id"]
        if method == "initialize":
            requested = params.get("protocolVersion")
            if not isinstance(requested, str):
                return _error(request_id, -32602, "invalid_params")
            protocol = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
            self._initialized = True
            return self._result(request_id, {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            })
        if method == "ping":
            return self._result(request_id, {})
        if method == "tools/list":
            return self._result(request_id, {"tools": TOOLS})
        if method == "tools/call":
            return self._call_tool(request_id, params, deadline or self.reader._deadline())
        return _error(request_id, -32601, "method_not_found")

    @staticmethod
    def _result(request_id: Any, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _call_tool(self, request_id: Any, params: dict, deadline) -> dict:
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or name not in TOOL_ARGUMENTS:
            return self._result(request_id, self._tool_error("invalid_params"))
        if not isinstance(arguments, dict):
            return self._result(request_id, self._tool_error("invalid_params"))
        extra = set(arguments) - TOOL_ARGUMENTS[name]
        if extra:
            # Identity, paths, SQL and unknown arguments are rejected before
            # any reader work happens.
            return self._result(request_id, self._tool_error("invalid_params"))
        try:
            if name == "list_runs":
                if "project" not in arguments:
                    raise ObserverError("invalid_params")
                payload = self.reader.list_runs(
                    arguments["project"],
                    arguments.get("state"),
                    arguments.get("cursor"),
                    arguments.get("limit"), deadline=deadline,
                )
            elif name == "get_run":
                if "run_id" not in arguments:
                    raise ObserverError("invalid_params")
                payload = self.reader.get_run(self.config.project, arguments["run_id"], deadline=deadline)
            else:
                if "project" not in arguments:
                    raise ObserverError("invalid_params")
                if arguments.get("after") is not None and not isinstance(arguments["after"], str):
                    raise ObserverError("invalid_params")
                payload = self.reader.list_events(
                    arguments["project"],
                    arguments.get("after"),
                    arguments.get("limit"), deadline=deadline,
                )
            response = self._result(request_id, self._tool_ok(self._public_view(payload)))
            deadline.bind_source(self.reader)
            return response
        except ObserverError as exc:
            return self._result(request_id, self._tool_error(exc.code))
        except (TypeError, ValueError):
            return self._result(request_id, self._tool_error("invalid_params"))

    def _public_view(self, value):
        if isinstance(value, list):
            return [self._public_view(item) for item in value]
        if not isinstance(value, dict):
            return value
        projected = {}
        for key, item in value.items():
            if key == "attempt_id":
                continue
            if key in {"seq", "occurrence"} and isinstance(item, int):
                projected["event_id" if key == "seq" else key] = self.reader.event_id(item)
            else:
                projected[key] = self._public_view(item)
        return projected

    @staticmethod
    def _tool_ok(payload: dict) -> dict:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
        }

    @staticmethod
    def _tool_error(code: str) -> dict:
        payload = {"error": {"code": code}}
        return {
            "content": [{
                "type": "text",
                "text": json.dumps(payload, separators=(",", ":"), sort_keys=True),
            }],
            "structuredContent": payload,
            "isError": True,
        }


def _secret_from_args(args: argparse.Namespace, environ: dict[str, str]) -> bytes:
    secret_file = args.cursor_secret_file or environ.get("OMB_OBSERVER_CURSOR_SECRET_FILE")
    secret_hex = args.cursor_secret_hex or environ.get("OMB_OBSERVER_CURSOR_SECRET_HEX")
    if secret_file:
        try:
            raw = Path(secret_file).expanduser().read_bytes()
        except OSError as exc:
            raise SystemExit(f"cannot read cursor secret file: {exc}")
        return raw.rstrip(b"\r\n")
    if secret_hex:
        try:
            return bytes.fromhex(secret_hex.strip())
        except ValueError as exc:
            raise SystemExit(f"invalid OMB_OBSERVER_CURSOR_SECRET_HEX: {exc}")
    raise SystemExit(
        "trusted cursor secret required: --cursor-secret-file or "
        "OMB_OBSERVER_CURSOR_SECRET_FILE (or hex via env)"
    )


def load_config(
    argv: list[str] | None = None,
    *,
    environ: dict[str, str] | None = None,
) -> ObserverConfig:
    env = dict(os.environ if environ is None else environ)
    parser = argparse.ArgumentParser(
        prog="runner-observer-mcp",
        description="Read-only stdio observer for a single omb-runner project.",
    )
    parser.add_argument("--db", default=env.get("OMB_OBSERVER_DB"), help="runner SQLite file")
    parser.add_argument(
        "--project-root",
        default=env.get("OMB_OBSERVER_PROJECT_ROOT"),
        help="trusted canonical repository root",
    )
    parser.add_argument(
        "--project",
        default=env.get("OMB_OBSERVER_PROJECT", "lagrangian"),
        help="opaque project label exposed to callers",
    )
    parser.add_argument(
        "--source-generation",
        default=env.get("OMB_OBSERVER_SOURCE_GENERATION"),
        help="source generation identifier",
    )
    parser.add_argument(
        "--cursor-secret-file",
        default=env.get("OMB_OBSERVER_CURSOR_SECRET_FILE"),
        help="file containing at least 32 random bytes",
    )
    parser.add_argument(
        "--cursor-secret-hex",
        default=env.get("OMB_OBSERVER_CURSOR_SECRET_HEX"),
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    if not args.db:
        parser.error("--db or OMB_OBSERVER_DB is required")
    if not args.project_root:
        parser.error("--project-root or OMB_OBSERVER_PROJECT_ROOT is required")
    if not args.source_generation:
        parser.error("--source-generation or OMB_OBSERVER_SOURCE_GENERATION is required")
    try:
        return ObserverConfig(
            db_path=Path(args.db).expanduser().absolute(),
            project_root=os.path.abspath(os.path.expanduser(args.project_root)),
            project=args.project,
            source_generation=args.source_generation,
            cursor_secret=_secret_from_args(args, env),
        )
    except ValueError as exc:
        parser.error(str(exc))


def serve(
    server: RpcServer,
    *,
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    source = stdin or sys.stdin.buffer
    sink = stdout or sys.stdout
    for message, error in request_frames(source, MAX_REQUEST_BYTES):
        deadline = None
        if error is not None:
            response = _error(None, error, "request_too_large" if error == -32600 else "parse_error")
        else:
            try:
                if isinstance(message, dict) and message.get("method") == "tools/call":
                    deadline = server.reader._deadline()
                response = server.handle(message, deadline=deadline)
            except Exception:
                response = _error(None, -32603, "internal_error")
        if response is not None:
            wire = json.dumps(response, ensure_ascii=True, separators=(",", ":"))
            if deadline is not None and not response.get("result", {}).get("isError") and "error" not in response:
                try:
                    deadline.bind_source(server.reader)
                except ObserverError as exc:
                    wire = json.dumps(server._result(response["id"], server._tool_error(exc.code)))
            sink.write(wire + "\n")
            sink.flush()


def main(argv: list[str] | None = None) -> int:
    config = load_config(argv)
    serve(RpcServer(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
