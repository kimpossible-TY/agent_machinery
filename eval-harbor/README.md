# eval-harbor

Harbor (`>=0.28.0`) custom agent adapter and 3-arm **SWE-bench Verified** pilot benchmark for `agent_machinery` (`omb-runner` + `model-selector`).

## 3-Arm Comparison Design

| Arm | Agent | Purpose |
| --- | --- | --- |
| **Arm A (Baseline)** | Harbor built-in `codex` (`openai/gpt-6.3-astra`) | Unwrapped model + default Codex loop |
| **Arm B (Harness Lift)** | `OmbRunnerFixedAgent` (`arm=fixed`, `openai/gpt-6.3-astra`) | Same model wrapped in `omb-runner` (`VERIFYING` + `GATING` + `FIX_LOOP`) |
| **Arm C (Full Harness + Multi-Executor Routing)** | `OmbRunnerRoutedAgent` (`arm=routed`, `catalog_mode=local`, `enable_opencode=true`, `live_selector=true`) | Local `codex` and `opencode` profiles, with the operator's availability and cooldown decisions |

## Setup

From the repository root, install the adapter and Selector in Harbor's Python 3.12+ environment. A sibling `../task-planner/src/task_planner` checkout is required; the VM bundle puts it under `task-planner` instead.

```sh
uv tool install --python 3.12 harbor --with-editable ./eval-harbor --with-editable ./model-selector
```

Use dedicated, restricted test credentials in disposable Docker environments. Running either example job can incur model and compute charges. The shipped jobs need `OPENAI_API_KEY` and `GEMINI_API_KEY` (live routing). Configure `model-selector/.state/readiness.local.json` with verified routes and owner-only permissions beforehand. Unknown routes remain unknown. Only install the adapter in trusted job images using the default root user; the installation step runs package installers as root. The adapter forwards API keys to the sandbox. Do not use production keys.

```sh
# Optional, only for jobs requiring OpenCode credentials:
export OMB_HARBOR_AUTH_DIR=/path/to/dedicated-test-config
# Optional, if the evaluation uses OPENGATEWAY_API_KEY:
export OMB_HARBOR_WITH_GATEWAY_KEY=1
```

## Run

### 1. 1-Task Smoke Test (recommended first)

```sh
harbor run -c eval-harbor/jobs/smoke_swebench_1task.yaml
```

### 2. 15-Task 3-Arm Pilot (`swebench-verified@1.0`)

```sh
harbor run -c eval-harbor/jobs/pilot_swebench_3arm.yaml
```

To run 20 tasks instead of 15, edit `n_tasks: 20` in `eval-harbor/jobs/pilot_swebench_3arm.yaml`.

### 3. Compare Results

```sh
python3 eval-harbor/scripts/compare_results.py \
  eval-harbor/jobs_out/omb-swebench-verified-3arm-pilot
```

The comparison rejects duplicate samples for a task and arm. A trial that fails before Runner writes metadata uses its configured arm. The held-out reward comes from Harbor. `git diff --check HEAD` is a local hygiene check; passing it alone establishes no benchmark result. A reported completion is Runner `DONE` or a normal baseline exit. A recovered trial passed after at least one retry. The report also shows average time, reported costs where available, and paired discordant counts (`A vs B`, `A vs C`, `B vs C`). Unreported model fees remain unknown.

## Running on an Ephemeral GCP VM

`run_on_gcp_vm.sh` automates the full disposable-VM lifecycle without touching any existing build VMs:
1. Creates a fresh On-Demand `x86_64` Ubuntu 24.04 VM (`e2-standard-8`, 32 GB RAM, 100 GB disk)
2. Copies runtime code, catalog, filtered readiness, and evaluation scripts. Bootstraps Docker/`uv`/Harbor and adds the VM user to the privileged Docker group.
3. Runs the job (`smoke`, `pilot`, or a trusted YAML in `eval-harbor/jobs/`)
4. Caps the compressed results stream during transfer and imports regular files under `eval-harbor/jobs_out/<job_name>`. Keep these private.
5. Attempts to delete the newly created VM on exit unless `--keep-vm` is passed. Check the cloud console after interruptions.
6. Prints the local 3-Arm comparison report via `compare_results.py`

The catalog projection keeps routes to available executor pools. If a step retains intent overrides and loses its default pool, the verifier role pool becomes that step's default.

```sh
# Preview the resolved GCP plan without creating any VM
bash eval-harbor/scripts/run_on_gcp_vm.sh pilot --project example-project --dry-run

# 1. 1-task 3-Arm smoke test (creates VM -> runs -> downloads results -> deletes VM)
bash eval-harbor/scripts/run_on_gcp_vm.sh smoke --project example-project

# 2. 15-task 3-Arm pilot (creates VM -> runs at concurrency 4 -> downloads results -> deletes VM)
bash eval-harbor/scripts/run_on_gcp_vm.sh pilot --project example-project --n-concurrent 4

# 3. 2-Arm SWE-bench Pro (Arm A `codex` vs Arm C `omb-runner-routed`, omits Arm B)
bash eval-harbor/scripts/run_on_gcp_vm.sh smoke-pro --project example-project --with-codex-auth --with-opencode-auth --with-gateway-key
bash eval-harbor/scripts/run_on_gcp_vm.sh pilot-pro --project example-project --with-codex-auth --with-opencode-auth --with-gateway-key --n-concurrent 4
```

The wrapper forwards `OPENAI_API_KEY`, `OPENAI_BASE_URL` and `GEMINI_API_KEY` when set. To use a ChatGPT Pro Codex subscription instead of `OPENAI_API_KEY`, pass `--with-codex-auth` (staging `OMB_HARBOR_CODEX_AUTH_FILE`, default `~/.codex/auth.json`, as `CODEX_AUTH_JSON_PATH` for both Arm A and Arms B/C). API values are staged in a private file. `--with-opencode-auth` sends only `auth.json` and optional `opencode.json[c]` from `OMB_HARBOR_AUTH_DIR`; `--with-gateway-key` sends `OPENGATEWAY_API_KEY`. All optional auth flags are off by default. Retained VMs and logs may contain secrets, including after failed transfers. Revoke test credentials and remove unused resources.

## Running Unit Tests

```sh
"$(uv tool dir)/harbor/bin/python" -B -m unittest discover -s eval-harbor/test -v
```
