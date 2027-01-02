#!/usr/bin/env bash
# Idempotent bootstrap script for running `eval-harbor` on a GCP Compute Engine Linux VM.
#
# Usage (on the GCP VM):
#   bash eval-harbor/scripts/setup_gcp_vm.sh [REPO_DIR]
#
# What it installs/configures:
#   - Docker Engine (docker.io) + adds current user to the `docker` group
#   - git, curl, tmux, python3
#   - uv + Harbor + editable `eval-harbor` (`omb-harbor`)
#   - Private dirs (~/.config/opencode, ~/.local/share/opencode) with chmod 700
#   - Verification via `eval-harbor/test/test_omb_harbor.py`

set -euo pipefail
# Reset umask to 022 before sudo apt-get so system/package files never inherit
# umask 077 from remote staging shells. Private dirs are tightened explicitly below.
umask 022

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
REPO_DIR="${1:-${DEFAULT_REPO_DIR}}"

if [ ! -d "${REPO_DIR}/eval-harbor" ] || [ ! -d "${REPO_DIR}/runner" ]; then
  echo "ERROR: ${REPO_DIR} does not look like an agent_machinery checkout." >&2
  exit 1
fi

echo "==> [1/5] Checking host resources"
uname -a
nproc
free -h || true
df -h / "${REPO_DIR}" || true

echo "==> [2/5] Installing system dependencies (Docker + Compose V2, git, curl, tmux)"
if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update -qq
  sudo apt-get install -y -qq ca-certificates curl git tmux python3
  if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
    sudo apt-get install -y -qq docker.io docker-compose-v2
  fi
  sudo systemctl enable --now docker || true
  docker compose version >/dev/null
  if ! id -nG "$USER" | grep -qw docker; then
    sudo usermod -aG docker "$USER"
    echo "NOTE: Added $USER to 'docker' group. Start a new login shell or run 'newgrp docker' if docker commands ask for sudo."
  fi
else
  echo "WARNING: apt-get not found; ensure docker, docker compose, git, curl, tmux, and python3 are installed." >&2
fi

echo "==> [3/5] Installing uv"
export PATH="${HOME}/.local/bin:${PATH}"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
if [ -f "${HOME}/.bashrc" ] && ! grep -q 'HOME/.local/bin' "${HOME}/.bashrc"; then
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> "${HOME}/.bashrc"
fi
uv --version

echo "==> [4/5] Installing Harbor + editable eval-harbor (omb-harbor)"
uv tool install --python 3.12 --force harbor --with-editable "${REPO_DIR}/eval-harbor" \
  --with-editable "${REPO_DIR}/model-selector"
harbor --version

echo "==> [5/5] Preparing private OpenCode config dirs & running unit tests"
mkdir -p "${HOME}/.config/opencode" "${HOME}/.local/share/opencode"
chmod 700 "${HOME}/.config/opencode" "${HOME}/.local/share/opencode"

HARBOR_PY="$(uv tool dir)/harbor/bin/python"
"${HARBOR_PY}" -B -m unittest discover -s "${REPO_DIR}/eval-harbor/test" -v

cat <<EOF

Setup complete on $(hostname)!

Next steps (run inside tmux so disconnecting SSH won't stop the benchmark):
  tmux new -s harbor
  cd "${REPO_DIR}"
  export OPENAI_API_KEY="sk-..."
  export GEMINI_API_KEY="..."   # for Arm C live_selector

  # 1. 1-task 3-Arm smoke test
  harbor run -c eval-harbor/jobs/smoke_swebench_1task.yaml

  # 2. 15-task 3-Arm pilot (adjust n_concurrent_trials for VM RAM; e.g. 4-6 on 64GB RAM)
  harbor run -c eval-harbor/jobs/pilot_swebench_3arm.yaml

  # 3. Print comparison table
  python3 eval-harbor/scripts/compare_results.py eval-harbor/jobs_out/omb-swebench-verified-3arm-pilot
EOF
