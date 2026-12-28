#!/usr/bin/env bash
# Idempotent bootstrap for dedicated Seoul 32 GB omb-runner GCP VM (`agent-runner-icn`).
# NOTE: Zero `rm` commands — uses `find ... -delete` only.
set -euo pipefail
# Default umask 022 so sudo installs/system files stay world-readable under
# Ubuntu's default sudoers (no umask_override). mktemp dirs are 0700 and
# private config below re-tightens with a subshell umask 077 where needed.
umask 022
scratch="$(mktemp -d)"
trap 'find "$scratch" -depth -delete' EXIT
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

export DEBIAN_FRONTEND=noninteractive
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

echo "==> [1/7] Host resources"
uname -a
nproc
free -h
df -h /

echo "==> [2/7] System packages (git, gh, docker, ripgrep, zstd, xvfb, openbox, fonts, python3)"
sudo apt-get update -qq
sudo apt-get install -y -qq \
  ca-certificates curl gnupg git jq ripgrep rsync zstd tmux sqlite3 unzip xz-utils \
  xvfb xauth openbox fonts-noto-cjk python3 python3-venv python3-pip procps docker.io
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
sudo docker pull python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149 || true

if ! command -v gh >/dev/null 2>&1; then
  sudo mkdir -p -m 755 /etc/apt/keyrings
  curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
    | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null
  sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
    | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
  sudo apt-get update -qq
  sudo apt-get install -y -qq gh
fi

if ! command -v google-chrome >/dev/null 2>&1; then
  echo "==> Installing Google Chrome Stable (.deb, non-snap)"
  CHROME_DEB="${scratch}/google-chrome-stable_current_amd64.deb"
  curl -fsSL https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb -o "${CHROME_DEB}"
  sudo apt-get install -y -qq "${CHROME_DEB}"
  find "${CHROME_DEB}" -delete
fi

echo "==> [3/7] Node.js 22 LTS, Yarn 1.22.22, Codex, jscpd, agent-desktop"
if ! command -v node >/dev/null 2>&1 || [ "$(node -v | sed 's/^v//' | cut -d. -f1)" -lt 22 ]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y -qq nodejs
fi
sudo npm install -g yarn@1.22.22 @openai/codex@latest jscpd@5.4.3 agent-desktop@1.4.1

echo "==> [4/7] uv, OpenCode 2.5.1, Antigravity CLI (agy), Cua Driver"
mkdir -p "$HOME/.local/bin" "$HOME/.config/omb-runner" "$HOME/Developer" "$HOME/worktrees"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi

if ! command -v opencode >/dev/null 2>&1; then
  OC_TAR="${scratch}/opencode-linux-x64-baseline.tar.gz"
  OC_DIR="${scratch}/opencode-unpack"
  mkdir -p "${OC_DIR}"
  curl -fsSL "https://opencode.ai/files/bin/2.5.1/opencode-linux-x64-baseline.tar.gz" -o "${OC_TAR}"
  echo "44fb9fb3de611c98ea42a1f5b5fc016952044f69afafd392b86f867b64291def  ${OC_TAR}" | sha256sum -c -
  tar -xzf "${OC_TAR}" -C "${OC_DIR}"
  OC_BIN="$(find "${OC_DIR}" -type f -name opencode | head -n 1)"
  install -m 755 "${OC_BIN}" "$HOME/.local/bin/opencode"
  find "${OC_DIR}" -delete
  find "${OC_TAR}" -delete
fi

if ! command -v agy >/dev/null 2>&1; then
  curl -fsSL https://antigravity.google/cli/install.sh | bash
fi

if ! command -v cua-driver >/dev/null 2>&1; then
  curl -fsSL https://cua.ai/driver/install.sh | bash || true
  if command -v cua-driver >/dev/null 2>&1; then
    cua-driver telemetry disable || true
  fi
fi

echo "==> [5/7] Typst & typlite Linux x86_64 binaries"
if ! command -v typst >/dev/null 2>&1; then
  TYPST_TAR="${scratch}/typst-linux.tar.xz"
  TYPST_DIR="${scratch}/typst-unpack"
  mkdir -p "${TYPST_DIR}"
  TYPST_URL="$(curl -fsSL https://api.github.com/repos/typst/typst/releases/latest \
    | jq -r '.assets[] | select(.name | test("x86_64-unknown-linux-musl\\.tar\\.xz$")) | .browser_download_url' | head -n 1)"
  if [ -n "${TYPST_URL}" ] && [ "${TYPST_URL}" != "null" ]; then
    curl -fsSL "${TYPST_URL}" -o "${TYPST_TAR}"
    tar -xJf "${TYPST_TAR}" -C "${TYPST_DIR}"
    TYPST_BIN="$(find "${TYPST_DIR}" -type f -name typst | head -n 1)"
    install -m 755 "${TYPST_BIN}" "$HOME/.local/bin/typst"
    find "${TYPST_DIR}" -delete
    find "${TYPST_TAR}" -delete
  fi
fi

if ! command -v typlite >/dev/null 2>&1; then
  TYPLITE_TMP="${scratch}/typlite-dl"
  mkdir -p "${TYPLITE_TMP}"
  TYPLITE_URL="$(curl -fsSL https://api.github.com/repos/Myriad-Dreamin/tinymist/releases/latest \
    | jq -r '.assets[] | select(.name | test("typlite.*x86_64.*linux.*(\\.tar\\.gz|\\.tar\\.xz)?$")) | .browser_download_url' | head -n 1)"
  if [ -n "${TYPLITE_URL}" ] && [ "${TYPLITE_URL}" != "null" ]; then
    curl -fsSL "${TYPLITE_URL}" -o "${TYPLITE_TMP}/asset"
    case "${TYPLITE_URL}" in
      *.tar.gz) tar -xzf "${TYPLITE_TMP}/asset" -C "${TYPLITE_TMP}" ;;
      *.tar.xz) tar -xJf "${TYPLITE_TMP}/asset" -C "${TYPLITE_TMP}" ;;
      *) mv "${TYPLITE_TMP}/asset" "${TYPLITE_TMP}/typlite" ;;
    esac
    TYPLITE_BIN="$(find "${TYPLITE_TMP}" -type f -name 'typlite*' ! -name 'asset' | head -n 1)"
    if [ -n "${TYPLITE_BIN}" ]; then
      install -m 755 "${TYPLITE_BIN}" "$HOME/.local/bin/typlite"
    fi
    find "${TYPLITE_TMP}" -delete
  fi
fi

if [ -d "$HOME/Developer/task-planner" ] && [ ! -x "$HOME/Developer/task-planner/.venv/bin/python" ]; then
  uv venv --python python3 "$HOME/Developer/task-planner/.venv"
  if [ -f "$HOME/Developer/task-planner/pyproject.toml" ]; then
    uv pip install --python "$HOME/Developer/task-planner/.venv/bin/python" -e "$HOME/Developer/task-planner" || true
  fi
fi

echo "==> [6/7] Configure PATH and 32 GB selective host.env"
if ! grep -q 'HOME/.local/bin' "$HOME/.bashrc" 2>/dev/null; then
  echo 'export PATH="$HOME/.local/bin:/usr/local/bin:/snap/bin:$PATH"' >> "$HOME/.bashrc"
fi
if [ ! -e "$HOME/.config/omb-runner/host.env" ]; then
( umask 077; cat <<'EOF' > "$HOME/.config/omb-runner/host.env"
# Selective 32 GB Linux VM profile for omb-runner (keeps 8 GB macOS defaults intact in code)
OMB_MAX_CONCURRENT_RUNS=3
OMB_MAX_PARALLEL_VERIFIERS=4
OMB_MAX_SUBPROCESS_RSS_MB=8192
OMB_SUBPROCESS_NICE=0
OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE=1
OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB=3072
EOF
)
chmod 600 "$HOME/.config/omb-runner/host.env"
fi

echo "==> [7/7] Install systemd timers (omb-runner-resume + omb-idle-autostop)"
if [ "${OMB_INSTALL_TIMERS:-0}" = 1 ]; then
# The service user's actual home (pw_dir), not an assumed /home/<user> layout.
user_home="$(getent passwd "${USER}" | cut -d: -f6)"
[ -n "${user_home}" ] || user_home="${HOME:-/home/${USER}}"
raw_machinery_root="${OMB_REMOTE_MACHINERY_ROOT:-${user_home}/Developer/agent_machinery}"
machinery_root="$(python3 -I -B "$script_dir/normalize-machinery-root.py" "$raw_machinery_root")" || {
  echo "invalid OMB_REMOTE_MACHINERY_ROOT: $raw_machinery_root" >&2
  exit 2
}
sudo install -d -o root -g root -m 755 /usr/local/lib/omb-runner
sudo install -o root -g root -m 644 "$script_dir/../src/omb_runner/machinery_root.py" /usr/local/lib/omb-runner/machinery_root.py
sudo install -o root -g root -m 644 "$script_dir/../src/omb_runner/state_locks.py" /usr/local/lib/omb-runner/state_locks.py
sudo install -o root -g root -m 755 "$script_dir/vm-idle-autostop.py" /usr/local/sbin/omb-idle-autostop
# Persist the installed root so standalone tools (custom --state-dir, e.g.
# omb-github-merge-gate) discover the same shutdown fence without inheriting
# OMB_REMOTE_MACHINERY_ROOT from systemd; state_machine reads this file.
sudo install -d -o root -g root -m 755 /etc/omb-runner
printf '%s\n' "${machinery_root}" | sudo tee /etc/omb-runner/machinery-root >/dev/null
sudo chmod 644 /etc/omb-runner/machinery-root
sudo tee /etc/systemd/system/omb-runner-resume.service >/dev/null <<EOF
[Unit]
Description=OpenMausBots omb-runner quota cooldown auto-resume
After=network-online.target

[Service]
Type=oneshot
User=${USER}
Environment=HOME=${user_home}
Environment=PATH=${user_home}/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=OMB_REMOTE_MACHINERY_ROOT=${machinery_root}
ExecStart=${machinery_root}/runner/bin/omb-runner resume --due
EOF

sudo tee /etc/systemd/system/omb-runner-resume.timer >/dev/null <<'EOF'
[Unit]
Description=Run omb-runner resume --due every 5 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=5min
Unit=omb-runner-resume.service

[Install]
WantedBy=timers.target
EOF

sudo tee /etc/systemd/system/omb-idle-autostop.service >/dev/null <<EOF
[Unit]
Description=Auto-poweroff agent-runner-icn after 45m of true idle
After=network-online.target

[Service]
Type=oneshot
User=root
ExecStart=/usr/bin/python3 -I -B /usr/local/sbin/omb-idle-autostop --user ${USER} --idle-minutes 45 --state-dir ${machinery_root}/runner/state
EOF

sudo tee /etc/systemd/system/omb-idle-autostop.timer >/dev/null <<'EOF'
[Unit]
Description=Check agent-runner-icn idle state every 5 minutes

[Timer]
OnBootSec=10min
OnUnitActiveSec=5min
Unit=omb-idle-autostop.service

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now omb-runner-resume.timer omb-idle-autostop.timer
fi

echo "==> Bootstrap complete!"
node -v
yarn -v
codex --version || true
opencode --version || true
agy --version || true
cua-driver --version || true
agent-desktop --version || true
typst --version || true
