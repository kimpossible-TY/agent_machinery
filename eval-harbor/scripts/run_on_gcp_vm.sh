#!/usr/bin/env bash
# End-to-end ephemeral GCP VM runner for `eval-harbor`:
#   1. Creates a disposable On-Demand x86_64 Ubuntu VM (isolated from any existing build VMs)
#   2. Syncs `agent_machinery` (+ optional OpenCode config/auth) and installs Docker/uv/Harbor
#   3. Runs the requested Harbor job (`smoke`, `pilot`, or a custom YAML path)
#   4. Downloads ONLY the job results (`eval-harbor/jobs_out/<job_name>`) back to this Mac
#   5. Always deletes the VM on exit (success, failure, or Ctrl+C) unless `--keep-vm` is set
#   6. Prints the 3-Arm comparison report locally via `compare_results.py`
#
# Usage:
#   export OPENAI_API_KEY="sk-..."
#   export GEMINI_API_KEY="..."   # required when job uses live_selector: true (smoke/pilot Arm C)
#   bash eval-harbor/scripts/run_on_gcp_vm.sh smoke --project <PROJECT_ID>
#   bash eval-harbor/scripts/run_on_gcp_vm.sh pilot --project <PROJECT_ID> --n-concurrent 4
#   bash eval-harbor/scripts/run_on_gcp_vm.sh pilot --project <PROJECT_ID> --dry-run

set -euo pipefail
umask 077

usage() {
  cat <<'EOF'
Usage: run_on_gcp_vm.sh <smoke|pilot|smoke-pro|pilot-pro|path/to/job.yaml> [OPTIONS]

Options:
  --project ID          GCP project ID (required)
  --zone ZONE           GCP zone (default: asia-northeast3-b)
  --machine-type TYPE   GCE machine type (default: e2-standard-8, 8 vCPU / 32 GB RAM)
  --disk-size GB        Boot disk size in GB (default: 100)
  --n-concurrent N      Override Harbor --n-concurrent (default: 1 for smoke, 4 for pilot)
  --name NAME           Custom ephemeral VM name (default: omb-harbor-eval-<timestamp>)
  --with-codex-auth     Stage Codex subscription auth.json (OMB_HARBOR_CODEX_AUTH_FILE, default ~/.codex/auth.json) instead of OPENAI_API_KEY
  --with-opencode-auth  Stage dedicated files from OMB_HARBOR_AUTH_DIR
  --with-gateway-key    Pass OPENGATEWAY_API_KEY to the routed arm
  --keep-vm             Keep the VM after finishing (for debugging; default deletes VM)
  --dry-run             Print the resolved lifecycle plan without creating any VM
  -h, --help            Show this help message
EOF
}

if [ $# -lt 1 ]; then
  usage >&2
  exit 2
fi

case "$1" in
  -h|--help)
    usage
    exit 0
    ;;
esac

JOB_ARG="$1"
shift

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

PROJECT=""
ZONE="asia-northeast3-b"
MACHINE_TYPE="e2-standard-8"
DISK_SIZE="100"
N_CONCURRENT=""
VM_NAME=""
WITH_CODEX_AUTH=0
WITH_OPENCODE_AUTH=0
WITH_GATEWAY_KEY=0
KEEP_VM=0
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --project)        PROJECT="$2"; shift 2 ;;
    --zone)           ZONE="$2"; shift 2 ;;
    --machine-type)   MACHINE_TYPE="$2"; shift 2 ;;
    --disk-size)      DISK_SIZE="$2"; shift 2 ;;
    --n-concurrent)   N_CONCURRENT="$2"; shift 2 ;;
    --name)           VM_NAME="$2"; shift 2 ;;
    --with-codex-auth) WITH_CODEX_AUTH=1; shift ;;
    --no-opencode-auth) WITH_OPENCODE_AUTH=0; shift ;;
    --with-opencode-auth) WITH_OPENCODE_AUTH=1; shift ;;
    --with-gateway-key) WITH_GATEWAY_KEY=1; shift ;;
    --keep-vm)        KEEP_VM=1; shift ;;
    --dry-run)        DRY_RUN=1; shift ;;
    -h|--help)        usage; exit 0 ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "${JOB_ARG}" in
  smoke)
    REL_JOB_YAML="eval-harbor/jobs/smoke_swebench_1task.yaml"
    DEFAULT_CONCURRENT=1
    JOB_PREFIX="omb-swebench-smoke"
    ;;
  pilot)
    REL_JOB_YAML="eval-harbor/jobs/pilot_swebench_3arm.yaml"
    DEFAULT_CONCURRENT=4
    JOB_PREFIX="omb-swebench-pilot"
    ;;
  smoke-pro)
    REL_JOB_YAML="eval-harbor/jobs/smoke_swebenchpro_1task.yaml"
    DEFAULT_CONCURRENT=2
    JOB_PREFIX="omb-swebenchpro-smoke"
    ;;
  pilot-pro)
    REL_JOB_YAML="eval-harbor/jobs/pilot_swebenchpro_2arm.yaml"
    DEFAULT_CONCURRENT=4
    JOB_PREFIX="omb-swebenchpro-pilot"
    ;;
  *)
    if [ -f "${JOB_ARG}" ]; then
      ABS_JOB="$(cd "$(dirname "${JOB_ARG}")" && pwd)/$(basename "${JOB_ARG}")"
    elif [ -f "${REPO_ROOT}/${JOB_ARG}" ]; then
      ABS_JOB="${REPO_ROOT}/${JOB_ARG}"
    else
      echo "ERROR: Job config not found: ${JOB_ARG}" >&2
      exit 2
    fi
    case "${ABS_JOB}" in
      "${REPO_ROOT}/eval-harbor/jobs/"*) REL_JOB_YAML="${ABS_JOB#${REPO_ROOT}/}" ;;
      *)
        echo "ERROR: Job config must live inside eval-harbor/jobs" >&2
        exit 2
        ;;
    esac
    DEFAULT_CONCURRENT=4
    JOB_PREFIX="$(basename "${REL_JOB_YAML%.*}")"
    ;;
esac

if [ -z "${N_CONCURRENT}" ]; then
  N_CONCURRENT="${DEFAULT_CONCURRENT}"
fi

if [[ ! "$REL_JOB_YAML" =~ ^eval-harbor/jobs/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.ya?ml$ ||
      -L "$REPO_ROOT/$REL_JOB_YAML" || ! -f "$REPO_ROOT/$REL_JOB_YAML" ]]; then
  echo "Invalid job filename" >&2
  exit 2
fi

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
if [ -z "${VM_NAME}" ]; then
  VM_NAME="omb-harbor-eval-${TIMESTAMP}"
fi
JOB_NAME="${JOB_PREFIX}-${TIMESTAMP}"
for value in "$PROJECT" "$ZONE" "$MACHINE_TYPE" "$VM_NAME"; do
  [[ "$value" =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "Check --project, --zone, --machine-type and --name" >&2; exit 2; }
done
for value in "$N_CONCURRENT" "$DISK_SIZE"; do
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || exit 2
done
LOCAL_OUT_DIR="${REPO_ROOT}/eval-harbor/jobs_out"
LOCAL_JOB_DIR="${LOCAL_OUT_DIR}/${JOB_NAME}"

if [ "${DRY_RUN}" -eq 1 ]; then
  cat <<EOF
[DRY-RUN] Ephemeral GCP Harbor Run Plan
  Project      : ${PROJECT}
  Zone         : ${ZONE}
  VM Name      : ${VM_NAME} (ephemeral=$([ "${KEEP_VM}" -eq 0 ] && echo "delete-on-exit" || echo "keep-vm"))
  Machine Type : ${MACHINE_TYPE} (disk: ${DISK_SIZE}GB pd-balanced, ubuntu-2404-lts-amd64)
  Job Config   : ${REL_JOB_YAML}
  Job Name     : ${JOB_NAME}
  Concurrency  : ${N_CONCURRENT}
  Codex Auth   : $([ "${WITH_CODEX_AUTH}" -eq 1 ] && echo "enabled (subscription auth.json)" || echo "disabled (OPENAI_API_KEY)")
  OpenCode Auth: $([ "${WITH_OPENCODE_AUTH}" -eq 1 ] && echo "enabled" || echo "disabled")
  Gateway Key  : $([ "${WITH_GATEWAY_KEY}" -eq 1 ] && echo "enabled" || echo "disabled")
  Local Output : ${LOCAL_JOB_DIR}
  OPENAI Key   : $([ "${WITH_CODEX_AUTH}" -eq 1 ] && echo "not-required (codex-auth)" || { [ -n "${OPENAI_API_KEY:-}" ] && echo "set" || echo "MISSING"; })
  GEMINI Key   : $([ -n "${GEMINI_API_KEY:-}" ] && echo "set" || echo "unset")
EOF
  exit 0
fi

if [ "${WITH_CODEX_AUTH}" -eq 0 ] && [ -z "${OPENAI_API_KEY:-}" ]; then
  echo "ERROR: Export OPENAI_API_KEY or pass --with-codex-auth before launching the benchmark VM." >&2
  exit 2
fi

if [ "${WITH_CODEX_AUTH}" -eq 1 ]; then
  export OMB_HARBOR_CODEX_AUTH_FILE="${OMB_HARBOR_CODEX_AUTH_FILE:-${CODEX_AUTH_JSON_PATH:-${HOME}/.codex/auth.json}}"
fi

if python3 -I -c '
import re, sys
from pathlib import Path
text = Path(sys.argv[1]).read_text(encoding="utf-8")
def is_truthy(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "yes", "on", "1")
    return bool(val)
try:
    import yaml  # type: ignore
    data = yaml.safe_load(text) or {}
    agents = data.get("agents") if isinstance(data, dict) else []
    needed = any(
        isinstance(a, dict) and isinstance(a.get("kwargs"), dict) and is_truthy(a["kwargs"].get("live_selector"))
        for a in (agents or [])
    )
except Exception:
    needed = bool(re.search(r"^\s*live_selector\s*:\s*[\x27\"]?(?:true|yes|on)[\x27\"]?\s*(?:#.*)?$", text, re.I | re.M))
raise SystemExit(0 if needed else 1)
' "${REPO_ROOT}/${REL_JOB_YAML}"; then
  if [ -z "${GEMINI_API_KEY:-}" ]; then
    echo "ERROR: ${REL_JOB_YAML} enables live_selector; export GEMINI_API_KEY before creating a VM." >&2
    exit 2
  fi
fi

if [ "$WITH_OPENCODE_AUTH" -eq 1 ]; then
  : "${OMB_HARBOR_AUTH_DIR:?Set OMB_HARBOR_AUTH_DIR to a dedicated directory}"
fi
if [ "$WITH_GATEWAY_KEY" -eq 1 ]; then
  : "${OPENGATEWAY_API_KEY:?Set OPENGATEWAY_API_KEY}"
fi
[[ ! -L "$LOCAL_OUT_DIR" && ! -e "$LOCAL_JOB_DIR" && ! -L "$LOCAL_JOB_DIR" ]] || exit 2
TMP_LOCAL="$(mktemp -d)"
RUN_TOKEN="$(python3 -I -c 'import secrets; print(secrets.token_hex(8))')"
VM_CREATE_ATTEMPTED=0
VM_CREATED=0
RESULTS_FETCHED=0
HARBOR_EXIT=0

fetch_results() {
  if [ "${VM_CREATED}" -ne 1 ] || [ "${RESULTS_FETCHED}" -eq 1 ]; then
    return 0
  fi
  echo "==> Downloading job results (${JOB_NAME}) from ${VM_NAME}"
  mkdir -p "${LOCAL_OUT_DIR}"
  if python3 -I "${SCRIPT_DIR}/extract_results.py" "${LOCAL_JOB_DIR}" -- \
    gcloud compute ssh --project="${PROJECT}" --zone="${ZONE}" "${VM_NAME}" --quiet --command \
      "tar -C ~/agent_machinery/eval-harbor/jobs_out -czf - -- '${JOB_NAME}'"; then
    RESULTS_FETCHED=1
    echo "==> Saved results to ${LOCAL_JOB_DIR}"
  else
    echo "ERROR: Results transfer or import failed for ${JOB_NAME}" >&2
    return 1
  fi
}

cleanup() {
  local orig_rc=$?
  set +e
  if [ "${VM_CREATED}" -eq 1 ]; then
    fetch_results || true
  fi
  if [ "${VM_CREATE_ATTEMPTED}" -eq 1 ]; then
    if [ "${KEEP_VM}" -eq 0 ]; then
      local live_token_err live_token
      live_token_err="${TMP_LOCAL}/gcloud-token.err"
      if live_token="$(gcloud compute instances describe "${VM_NAME}" \
        --project="${PROJECT}" --zone="${ZONE}" --quiet \
        --format='value(labels.omb-run-token)' 2>"${live_token_err}")"; then
        if [ "${live_token}" = "${RUN_TOKEN}" ]; then
          echo "==> Deleting ephemeral VM ${VM_NAME} (${ZONE})"
          if ! gcloud compute instances delete "${VM_NAME}" \
            --project="${PROJECT}" --zone="${ZONE}" --quiet; then
            echo "Failed to delete ${VM_NAME}; check the instance and charges" >&2
            orig_rc=1
          fi
        else
          echo "NOTE: Skipping deletion of ${VM_NAME}; instance is not owned by this run (token mismatch)." >&2
        fi
      else
        if grep -qi "was not found" "${live_token_err}"; then
          :
        else
          cat "${live_token_err}" >&2
          echo "Failed to verify ownership of ${VM_NAME} before deletion; check the instance and charges" >&2
          orig_rc=1
        fi
      fi
    else
      echo "==> --keep-vm set: VM ${VM_NAME} was left running. Delete manually when done:"
      echo "    gcloud compute instances delete ${VM_NAME} --project=${PROJECT} --zone=${ZONE} --quiet"
    fi
  fi
  find "${TMP_LOCAL}" -delete 2>/dev/null || true
  exit "${orig_rc}"
}
trap cleanup EXIT

echo "==> [0/5] Validating local auth & staging runtime bundle before VM creation"
BUNDLE_TAR="${TMP_LOCAL}/runtime.tar.gz"
PACK_ARGS=(--pack-only "${BUNDLE_TAR}" --job "${REL_JOB_YAML##*/}")
if [ "${WITH_CODEX_AUTH}" -eq 1 ]; then
  PACK_ARGS+=(--with-codex-auth)
fi
if [ "${WITH_OPENCODE_AUTH}" -eq 1 ]; then
  PACK_ARGS+=(--with-opencode-auth)
fi
bash "${SCRIPT_DIR}/sync_to_gcp_vm.sh" "${PACK_ARGS[@]}"

echo "==> [1/5] Checking VM name availability & creating ephemeral VM ${VM_NAME} (${MACHINE_TYPE}, ${DISK_SIZE}GB, ${ZONE})"
DESCRIBE_ERR="${TMP_LOCAL}/gcloud-describe.err"
if gcloud compute instances describe "${VM_NAME}" \
  --project="${PROJECT}" --zone="${ZONE}" --quiet >/dev/null 2>"${DESCRIBE_ERR}"; then
  echo "ERROR: VM '${VM_NAME}' already exists in ${PROJECT}/${ZONE}; refusing to overwrite or delete an existing instance." >&2
  exit 2
fi
if ! grep -qi "was not found" "${DESCRIBE_ERR}"; then
  cat "${DESCRIBE_ERR}" >&2
  echo "ERROR: Could not verify whether VM '${VM_NAME}' already exists; aborting before creation." >&2
  exit 1
fi
VM_CREATE_ATTEMPTED=1
CREATE_ERR="${TMP_LOCAL}/gcloud-create.err"
if ! gcloud compute instances create "${VM_NAME}" \
  --project="${PROJECT}" \
  --zone="${ZONE}" \
  --machine-type="${MACHINE_TYPE}" \
  --image-family=ubuntu-2404-lts-amd64 \
  --image-project=ubuntu-os-cloud \
  --boot-disk-size="${DISK_SIZE}GB" \
  --boot-disk-type=pd-balanced \
  --no-service-account --no-scopes \
  --labels="purpose=omb-harbor-eval,ephemeral=true,omb-run-token=${RUN_TOKEN}" \
  --quiet 2>"${CREATE_ERR}"; then
  cat "${CREATE_ERR}" >&2
  if grep -Eqi "already[[:space:]]+exists|alreadyExists" "${CREATE_ERR}"; then
    VM_CREATE_ATTEMPTED=0
  fi
  exit 1
fi
VM_CREATED=1

echo "==> [2/5] Waiting for SSH on ${VM_NAME}"
SSH_READY=0
for i in $(seq 1 30); do
  if gcloud compute ssh --project="${PROJECT}" --zone="${ZONE}" "${VM_NAME}" --quiet \
    --ssh-flag="-o ConnectTimeout=5" --command "true" >/dev/null 2>&1; then
    SSH_READY=1
    break
  fi
  sleep 3
done
if [ "${SSH_READY}" -ne 1 ]; then
  echo "ERROR: Timed out waiting for SSH on ${VM_NAME}." >&2
  exit 1
fi

echo "==> [3/5] Uploading prebuilt bundle & bootstrapping Docker/uv/Harbor on ${VM_NAME}"
SYNC_ARGS=("${VM_NAME}" "${ZONE}" --project "${PROJECT}" --prebuilt-tarball "${BUNDLE_TAR}")
bash "${SCRIPT_DIR}/sync_to_gcp_vm.sh" "${SYNC_ARGS[@]}"

echo "==> [4/5] Staging ephemeral runtime API env and running Harbor (${JOB_NAME})"
ENV_FILE="${TMP_LOCAL}/run.env"
(
  umask 077
  : > "${ENV_FILE}"
  if [ "$WITH_CODEX_AUTH" -eq 1 ]; then
    keys=(OPENAI_BASE_URL GEMINI_API_KEY)
    echo 'export CODEX_AUTH_JSON_PATH="$HOME/agent_machinery/credentials/codex-auth.json"' >> "$ENV_FILE"
  else
    keys=(OPENAI_API_KEY OPENAI_BASE_URL GEMINI_API_KEY)
  fi
  if [ "$WITH_GATEWAY_KEY" -eq 1 ]; then
    keys+=(OPENGATEWAY_API_KEY)
    echo 'export OMB_HARBOR_WITH_GATEWAY_KEY=1' >> "$ENV_FILE"
  fi
  if [ "$WITH_OPENCODE_AUTH" -eq 1 ]; then
    echo 'export OMB_HARBOR_AUTH_DIR="$HOME/agent_machinery/credentials"' >> "$ENV_FILE"
  fi
  for key in "${keys[@]}"; do
    val="${!key:-}"
    if [ -n "${val}" ]; then
      printf 'export %s=%q\n' "${key}" "${val}" >> "${ENV_FILE}"
    fi
  done
)
gcloud compute scp --project="${PROJECT}" --zone="${ZONE}" --quiet \
  "${ENV_FILE}" "${VM_NAME}:agent_machinery/run.env"

set +e
gcloud compute ssh --project="${PROJECT}" --zone="${ZONE}" "${VM_NAME}" --quiet --command \
  "set -euo pipefail; \
   cd ~/agent_machinery; \
   chmod 600 run.env; \
   trap 'rm -f run.env credentials/{auth.json,codex-auth.json,opencode.json,opencode.jsonc}' EXIT; \
   source ./run.env; \
   export PATH=\"\$HOME/.local/bin:\$PATH\"; \
   harbor run -c '${REL_JOB_YAML}' --job-name '${JOB_NAME}' -o eval-harbor/jobs_out -n '${N_CONCURRENT}'"
HARBOR_EXIT=$?
set -e

echo "==> [5/5] Fetching results before VM teardown"
fetch_results

if [ -d "${LOCAL_JOB_DIR}" ]; then
  echo ""
  echo "=== 3-Arm Comparison Report (${JOB_NAME}) ==="
  python3 -I "${SCRIPT_DIR}/compare_results.py" "${LOCAL_JOB_DIR}"
fi

exit "${HARBOR_EXIT}"
