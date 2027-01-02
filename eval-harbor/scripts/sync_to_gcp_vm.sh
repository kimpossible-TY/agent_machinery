#!/usr/bin/env bash
# Bootstrap a fresh, dedicated VM; never overlay an existing checkout or login.
# Supports `--pack-only <OUT.tar.gz>` so callers can validate & build the bundle locally
# before creating any billable VM, and `--prebuilt-tarball <IN.tar.gz>` to upload it.
set -euo pipefail
umask 077

pack_only=""
prebuilt=""
if [ "${1:-}" = "--pack-only" ]; then
  if [ "$#" -lt 2 ]; then
    echo "Usage: $0 --pack-only OUT.tar.gz [--job FILENAME.yaml] [--with-opencode-auth] [--with-codex-auth]" >&2
    exit 2
  fi
  pack_only="$2"
  shift 2
  instance=""
  zone=""
else
  if [ "$#" -lt 4 ]; then
    echo "Usage: $0 INSTANCE ZONE --project PROJECT [--job FILENAME.yaml] [--with-opencode-auth] [--with-codex-auth] [--prebuilt-tarball FILE.tar.gz]" >&2
    exit 2
  fi
  instance="$1"
  zone="$2"
  shift 2
fi

project=""
job=""
with_auth=0
with_codex_auth=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --project) project="$2"; shift 2 ;;
    --job) job="$2"; shift 2 ;;
    --with-opencode-auth) with_auth=1; shift ;;
    --with-codex-auth) with_codex_auth=1; shift ;;
    --prebuilt-tarball) prebuilt="$2"; shift 2 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
tmp="$(mktemp -d)"
trap 'find "$tmp" -depth -delete' EXIT

pack_bundle() {
  local dest_tar="$1"
  mkdir "$tmp/runtime"
  PYTHONPATH="$root/eval-harbor/src:$root/model-selector/src" \
    python3 -P -B -m omb_harbor.runtime "$root" "$tmp/runtime"
  if [ -n "$job" ]; then
    [[ "$job" =~ ^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.ya?ml$ ]] || exit 2
    source_job="$root/eval-harbor/jobs/$job"
    [[ -f "$source_job" && ! -L "$source_job" && ! -L "$root/eval-harbor/jobs" ]] || exit 2
    cp "$source_job" "$tmp/runtime/eval-harbor/jobs/$job"
  fi
  entries=(runtime)
  need_creds=0
  if [ "$with_auth" -eq 1 ]; then
    # Only dedicated files from an explicitly selected directory.
    auth="${OMB_HARBOR_AUTH_DIR:?Set OMB_HARBOR_AUTH_DIR to a dedicated directory}"
    [[ -d "$auth" && ! -L "$auth" && -f "$auth/auth.json" && ! -L "$auth/auth.json" ]] || exit 2
    mkdir -p "$tmp/credentials"
    need_creds=1
    for name in auth.json opencode.json opencode.jsonc; do
      if [[ -f "$auth/$name" && ! -L "$auth/$name" ]]; then
        install -m 600 "$auth/$name" "$tmp/credentials/$name"
      fi
    done
  fi
  if [ "$with_codex_auth" -eq 1 ]; then
    codex_auth="${OMB_HARBOR_CODEX_AUTH_FILE:?Set OMB_HARBOR_CODEX_AUTH_FILE to a regular Codex auth.json}"
    [[ -f "$codex_auth" && ! -L "$codex_auth" ]] || exit 2
    python3 -I -c 'import json, pathlib, sys; d = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")); assert isinstance(d, dict)' "$codex_auth" || exit 2
    mkdir -p "$tmp/credentials"
    need_creds=1
    install -m 600 "$codex_auth" "$tmp/credentials/codex-auth.json"
  fi
  if [ "$need_creds" -eq 1 ]; then
    entries+=(credentials)
  fi
  COPYFILE_DISABLE=1 tar -C "$tmp" -czf "$dest_tar" "${entries[@]}"
}

if [ -n "$pack_only" ]; then
  [[ ! -L "$pack_only" ]] || exit 2
  pack_bundle "$pack_only"
  exit 0
fi

for value in "$instance" "$zone" "$project"; do
  [[ "$value" =~ ^[a-z0-9][a-z0-9-]*$ ]] || exit 2
done

if [ -n "$prebuilt" ]; then
  [[ -f "$prebuilt" && ! -L "$prebuilt" ]] || exit 2
  bundle_tar="$prebuilt"
else
  bundle_tar="$tmp/runtime.tar.gz"
  pack_bundle "$bundle_tar"
fi

flags=(--project="$project" --zone="$zone" --quiet)
status=$(gcloud compute instances describe "$instance" "${flags[@]}" --format='value(status)')
[[ "$status" == RUNNING ]] || { echo "VM must already be running" >&2; exit 1; }
gcloud compute ssh "${flags[@]}" "$instance" --command \
  'set -eu; umask 077; mkdir "$HOME/agent_machinery"'
gcloud compute scp "${flags[@]}" "$bundle_tar" "$instance:agent_machinery/runtime.tar.gz"
gcloud compute ssh "${flags[@]}" "$instance" --command '
  set -eu; umask 077
  cd "$HOME/agent_machinery"
  trap "rm -f runtime.tar.gz" EXIT
  tar -xzf runtime.tar.gz
  mv runtime/* .
  rmdir runtime
  bash eval-harbor/scripts/setup_gcp_vm.sh "$PWD"
'
