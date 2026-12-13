"""Local Supervisor read client for the private Tailscale Serve route."""
import argparse
import http.client
import json
from pathlib import Path
import plistlib
import sys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("method", choices=["events/list", "tools/list", "list_runs", "list_events", "get_run"])
    parser.add_argument("--run-id")
    parser.add_argument("--state")
    parser.add_argument("--cursor")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    with (Path.home() / "Library/LaunchAgents/com.taeyoung.runner-dots.plist").open("rb") as fp:
        env = plistlib.load(fp)["EnvironmentVariables"]
    method, params = args.method, {}
    if "/" not in method:
        arguments = {"project": "lagrangian", "limit": args.limit}
        if method == "get_run":
            if not args.run_id:
                parser.error("--run-id required")
            arguments = {"run_id": args.run_id}
        elif method == "list_runs":
            if args.state:
                arguments["state"] = args.state
            if args.cursor:
                arguments["cursor"] = args.cursor
        elif args.cursor:
            arguments["after"] = args.cursor
        params = {"name": method, "arguments": arguments}
        method = "tools/call"
    token = Path(env["OMB_DOTS_KEY"]).read_text().strip()
    conn = http.client.HTTPSConnection(env["OMB_DOTS_HOST"], timeout=8)
    try:
        for index, (operation, options) in enumerate([
            ("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                            "clientInfo": {"name": "supervisor-read", "version": "1"}}),
            ("notifications/initialized", {}), (method, params)]):
            message = {"jsonrpc": "2.0", "method": operation, "params": options}
            if index != 1:
                message["id"] = index
            conn.request("POST", "/runner-mcp", json.dumps(message),
                         {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                          "Accept": "application/json, text/event-stream"})
            response = conn.getresponse()
            raw = response.read()
            if response.status != (202 if index == 1 else 200):
                sys.exit(f"MCP HTTP {response.status}")
            if index != 1:
                reply = json.loads(raw)
                if "error" in reply:
                    sys.exit("MCP request failed")
        result = reply["result"]
        print(json.dumps(result.get("structuredContent", result), ensure_ascii=False))
        return int(bool(result.get("isError")))
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
