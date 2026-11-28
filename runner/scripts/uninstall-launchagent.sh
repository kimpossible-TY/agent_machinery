#!/bin/zsh
set -euo pipefail

LABEL="com.taeyoung.omb-runner-resume"
launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
find "$HOME/Library/LaunchAgents" -maxdepth 1 -name "${LABEL}.plist" -delete
echo "uninstalled:${LABEL}"
