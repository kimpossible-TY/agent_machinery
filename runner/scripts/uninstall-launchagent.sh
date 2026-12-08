#!/bin/zsh
set -euo pipefail

LABEL="${OMB_LAUNCHAGENT_LABEL:-com.omb.runner-resume}"
launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
find "$HOME/Library/LaunchAgents" -maxdepth 1 -name "${LABEL}.plist" -delete
echo "uninstalled:${LABEL}"
