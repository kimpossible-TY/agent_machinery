#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUNNER_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TEMPLATE="$RUNNER_ROOT/launchd/com.omb.runner-resume.plist.template"
LABEL="${OMB_LAUNCHAGENT_LABEL:-com.omb.runner-resume}"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
LOG_DIR="${OMB_LAUNCHAGENT_LOG_DIR:-$HOME/Library/Logs/omb-runner}"
PYTHON_BIN="${OMB_PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"

mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"

"$PYTHON_BIN" -B - "$TEMPLATE" "$PLIST" "$HOME" "$RUNNER_ROOT" "$LOG_DIR" "$LABEL" "$PYTHON_BIN" <<'PY'
import plistlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

template_path, out_path, home_dir, runner_root, log_dir, label, python_bin = sys.argv[1:8]
values = {"__HOME__": home_dir, "__RUNNER_ROOT__": runner_root, "__LOG_DIR__": log_dir,
          "__LABEL__": label, "__PYTHON_BIN__": python_bin}
placeholder = re.compile("|".join(values))


def render(value):
    if isinstance(value, str):
        return placeholder.sub(lambda match: values[match[0]], value)
    if isinstance(value, list):
        return [render(item) for item in value]
    if isinstance(value, dict):
        return {key: render(item) for key, item in value.items()}
    return value


payload = render(plistlib.loads(Path(template_path).read_bytes()))
target = Path(out_path)
with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
    candidate = Path(tmp) / target.name
    candidate.write_bytes(plistlib.dumps(payload, sort_keys=False))
    candidate.chmod(0o600)
    subprocess.run(["plutil", "-lint", str(candidate)], check=True, stdout=subprocess.DEVNULL)
    candidate.replace(target)
PY

launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed:${PLIST}"
