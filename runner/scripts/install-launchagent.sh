#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUNNER_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TEMPLATE="$RUNNER_ROOT/launchd/com.taeyoung.omb-runner-resume.plist.template"
LABEL="com.taeyoung.omb-runner-resume"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
LOG_DIR="$HOME/Library/Logs/DevSSDServices"

mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"

/opt/homebrew/bin/python3 -B - "$TEMPLATE" "$PLIST" "$HOME" "$RUNNER_ROOT" "$LOG_DIR" <<'PY'
import sys
from pathlib import Path

template_path, out_path, home_dir, runner_root, log_dir = sys.argv[1:6]
text = Path(template_path).read_text(encoding="utf-8")
text = (
    text.replace("__HOME__", home_dir)
    .replace("__RUNNER_ROOT__", runner_root)
    .replace("__LOG_DIR__", log_dir)
)
target = Path(out_path)
target.write_text(text, encoding="utf-8")
target.chmod(0o600)
PY

plutil -lint "$PLIST" >/dev/null
launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed:${PLIST}"
