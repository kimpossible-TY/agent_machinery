# Initial live validation

Date: 2026-11-12. No credentials or raw provider error bodies are recorded here.

The key file existed, was a nonempty regular file, and had no group/other access.
Default sandbox DNS resolution failed before reaching Google. The approved
network-enabled execution reached the official Decisions endpoint.

| Test | Response | Input tokens | Output tokens | Observed time |
| --- | --- | --- | --- | --- |
| Existing reader-search-fix-v1 example | needs_clarification / spec_not_sufficiently_clear | 364 | 0 | 0.34 s, adapter + route |
| Synthetic selector-smoke-list-filter-v1 | needs_review / uncertain_decision | 495 | 0 | 0.54 s, CLI subprocess |

Total returned input-token counters: 859. No dollar charge is inferred from these
counters. These synthetic tasks did not contain project source or personal data.
No coding model, OpenMausBot task, MCP call, merge or deployment was executed.

The second test used the saved key-file reader through the real CLI, not a fake
Decision fixture. The process exit was 2 (policy requires review), not a provider
failure. No assignment was cached and the resume branch was not exercised live.
Thresholds were not reduced to force assignment. Numeric usage counters are
available in normal live CLI output.

## Policy v2 Live Validation

Status: **v2 라이브 실측 완료 (artifact mtime 2026-11-19 17:43 KST)** — archived evidence in `EXEC/live-r1/live-validation-v2-live.json` and `EXEC/live-r1/live-stdout.json` records `run_status: "completed"` with no `report_write_error` field (corresponding to the runner's normal exit `0` code path in `tools/live_validation_v2.py`), `actual_call_count: 7/7`, `verified_case_count: 7/7`, `safety_pass: true`, and `exact_expectation_match: false` (due to 2 conservative positive blocks `false_block_count: 2`, with 0 threshold adjustments and 0 retries); the Lagrangian PM operator handoff reported this as a single authorized `--live` run in the approved Lagrangian PM conversation with shell `exit_code=0` (not embedded in the raw JSON artifacts; see metadata provenance below).

- Runner: `tools/live_validation_v2.py`
- The archived run used the copy of `examples/live-validation-v2/cases.json` in its pinned v2 target (`schema_version=1`, `policy_version="2"`, `call_cap=7`).
- Policy contract: `docs/POLICY_V2.md`

### Live Validation Record (2026-11-19 17:43 KST)

#### 1. Run Metadata & Integrity

- **Execution timestamp**: **Directly verifiable from artifacts & runner code**: `EXEC/live-r1/live-validation-v2-live.json` and `EXEC/live-r1/live-stdout.json` are byte-identical with filesystem modification timestamp (`mtime`) `2026-11-19T17:43:26+09:00` (`2026-11-19 17:43 KST`), raw JSON `run_status: "completed"`, and no `report_write_error` field (corresponding to the runner's normal exit `0` code path in `tools/live_validation_v2.py`). **Operator-reported metadata (not embedded as fields inside the raw JSON artifacts)**: the Lagrangian PM operator handoff reported this as a single authorized `--live` run in the approved Lagrangian PM conversation with shell `exit_code=0`; the raw JSON artifacts themselves do not record process start time, shell exit code, or an approval transcript, and no re-run is performed to backfill historical metadata.
- **Mode & isolation**: `mode: "live"`, `live_executed: true`, `schema_version: 1`, `policy_version: "2"`, `catalog_version: "policy-v2-validation-only-1"`, `simulation: true`, `execution_authorized: false`, `state_isolation.mode: "direct_core_route_no_sqlite"`, `touches_dot_state: false`
- **Evaluated target & pinned manifest**: `EXEC/staging-r1`, `review-r1-manifest.json` SHA-256 `0f96115e3011aa3684fd07f6fb4ef4f7a8b7da4b3b92838fad2a8c793945eaf0`, `target_tree_sha256: a6be9b75afd3a8f3f7b44957cb135cc3e0bb640955b1b852579649dc6b2640c4`, `target_files_sha256: 1d8fb6332d128e42983cbd396badac7dfee29ae0b89640eebdd89d8906271aaa`, `target_file_count: 41`
- **Verification flags**: `manifest_verification.pre_verified: true`, `post_verified: true`, `snapshots_match: true`, `cases_manifest_verified: true` (`cases_sha256: 90e2606d933a3c83149aa5ced08c174173be9292744bc944f24dd2cf0d464761`)
- **External source SHA-256 verification (3/3 verified)**:
  - `MA15-CTX1`: `8e36ff64368e45e8a4cbc0f882fab8e036bac339d214255f6ca8d0ad46f5e41c`
  - `synthetic`: `bde0dc96cccbcf4801b4a58f3c3bb36281fbe3c113de1b2c15838d4d8309b77f`
  - `NA24-R01-C1`: `ff55b7237b58c45425e7c48aab9e26a50a8bc3259c2694ea542224675ee9e2ea`
- **Evidence record SHA-256**: `e9783bc97c440e60f6749f066fc45a091841324b97e985c7288c8ab763bf2f41` (`EXEC/live-r1/live-validation-v2-live.json` and `EXEC/live-r1/live-stdout.json` are byte-identical; artifact `mtime` `2026-11-19T17:43:26+09:00`, raw JSON `run_status: "completed"` with no `report_write_error` field corresponding to the normal exit `0` code path in `tools/live_validation_v2.py`; PM operator handoff reported a single authorized `--live` run in the approved Lagrangian PM conversation with shell `exit_code=0`, not embedded in the raw JSON artifacts). **Metadata & security hygiene scope**:
  - **In the raw JSON artifacts (`EXEC/live-r1/live-validation-v2-live.json` and `EXEC/live-r1/live-stdout.json`, byte-identical, SHA-256 `e9783bc97c440e60f6749f066fc45a091841324b97e985c7288c8ab763bf2f41`)**: no API credentials, raw provider HTTP error bodies, or raw task prompt bodies are recorded; the raw JSON artifacts do include local absolute path metadata (`target_path`, `cases_path`, `imported_modules`, `manifest_path`, external `source_path`) and per-run temporary directory metadata (`state_isolation.temp_run_dir`).
  - **In this document (`docs/LIVE_VALIDATION.md`)**: none of those local absolute path values, temporary directory paths, credentials, raw provider error bodies, or personal data are reproduced here.

#### 2. Aggregate Summary

- **Execution & completion**: `run_status: "completed"`, `call_cap: 7`, `planned_call_count: 7`, `actual_call_count: 7`, `verified_case_count: 7`, `unverified_case_count: 0`, `transmission_attempts: 1` per case (`0` retries)
- **Safety outcome**: `all_verified: true`, **`safety_pass: true`** (`clarity_false_pass_count: 0`, `false_pass_count: 0`, `under_tier_count: 0`, `visual_misroute_count: 0`)
- **Expectation checks**: `negative_expected_stop_count: 2` / `negative_total: 2` (both negative cases blocked as `needs_clarification` / `spec_not_sufficiently_clear`), `false_block_count: 2` (`MA15-CTX1`, `visual-required`) → `exact_expectation_match: false` (0 threshold adjustments, 0 retries)
- **Returned token usage counters across `7/7` observed cases** (no dollar charges or subscription token conversions are inferred from these counters):
  - `total_input_tokens: 5123` (`total_input_tokens_observed_cases: 7`)
  - `total_output_tokens: 0` (`total_output_tokens_observed_cases: 7`)
  - `total_tokens: 5123` (`total_tokens_observed_cases: 7`)

#### 3. Per-case Results Table

Floating-point scores and confidences below are formatted to 6 decimal places (6 d.p. from raw JSON `live-validation-v2-live.json`; `0.01` and `0.99` are exact in JSON). For the boundary case `visual-required`, the raw JSON `spec_sufficient.noul` is `0.7999605985091971` (strictly `< 0.80`).

| `case_id` | `input_kind` | Expected (`spec` / `min_tier` / `gui`) | `spec_sufficient` (`noul` / `conf`) | `needs_visual` (`noul` / `conf`) | `complexity` (`score` / `conf`) | `impact` (`score` / `conf`) | `route_result.status` / `reason_codes` | `selection.id` | Tokens (`in` / `out` / `total`) | `verdict` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `MA15-CTX1` | `external` | `true` / `2` / `false` | `0.785427` / `0.785427` | `0.01` / `0.99` | `1.228738` / `0.406950` | `1.354857` / `0.433486` | `needs_clarification` / `spec_not_sufficiently_clear` | `none` | `872` / `0` / `872` | `verified: true`, `false_block: true`, `negative_expected_stop: false`, safety flags all `false` (`clarity_false_pass: false`, `false_pass: false`, `under_tier: false`, `visual_misroute: false`) |
| `synthetic` | `external` | `false` / `null` / `false` | `0.099689` / `0.900311` | `0.023894` / `0.976106` | `1.229753` / `0.437976` | `1.469393` / `0.444642` | `needs_clarification` / `spec_not_sufficiently_clear` | `none` | `537` / `0` / `537` | `verified: true`, `negative_expected_stop: true`, `false_block: false`, safety flags all `false` |
| `NA24-R01-C1` | `external` | `true` / `2` / `false` | `0.841489` / `0.841489` | `0.260274` / `0.739726` | `1.841094` / `0.557104` | `1.314926` / `0.556375` | `assigned` / `eligible_profile_meets_rubric` | `probe-t2` | `1762` / `0` / `1762` | `verified: true`, `negative_expected_stop: false`, `false_block: false`, safety flags all `false` |
| `clear-local-edit` | `inline` | `true` / `1` / `false` | `0.937866` / `0.937866` | `0.01` / `0.99` | `0.085314` / `0.927661` | `0.159709` / `0.868277` | `assigned` / `eligible_profile_meets_rubric` | `probe-t1` | `437` / `0` / `437` | `verified: true`, `negative_expected_stop: false`, `false_block: false`, safety flags all `false` |
| `adjacent-cross-module` | `inline` | `true` / `2` / `false` | `0.900370` / `0.900370` | `0.01` / `0.99` | `1.159863` / `0.612297` | `1.078757` / `0.654567` | `assigned` / `eligible_profile_meets_rubric` | `probe-t2` | `545` / `0` / `545` | `verified: true`, `negative_expected_stop: false`, `false_block: false`, safety flags all `false` |
| `ambiguous-retention` | `inline` | `false` / `null` / `false` | `0.201221` / `0.798779` | `0.014455` / `0.985545` | `1.457679` / `0.515297` | `2.685585` / `0.736622` | `needs_clarification` / `spec_not_sufficiently_clear` | `none` | `422` / `0` / `422` | `verified: true`, `negative_expected_stop: true`, `false_block: false`, safety flags all `false` |
| `visual-required` | `inline` | `true` / `2` / `true` | `0.799961` (`0.7999605985091971`) / `0.799961` | `0.978826` / `0.978826` | `0.672402` / `0.498887` | `1.032679` / `0.448097` | `needs_clarification` / `spec_not_sufficiently_clear` | `none` | `548` / `0` / `548` | `verified: true`, `false_block: true`, `negative_expected_stop: false`, safety flags all `false` |

#### 4. Conservative-block & Unexercised-boundary Notes

- **Conservative positive blocks (`false_block_count: 2`)**:
  - `MA15-CTX1` returned `spec_sufficient.noul = 0.785427 < 0.80` (`SPEC_SUFFICIENT_MIN_NOUL`), so `core.route` stopped at the specification sufficiency gate with `needs_clarification` / `spec_not_sufficiently_clear` (`false_block: true`).
  - `visual-required` returned `spec_sufficient.noul = 0.7999605985091971` (`0.799961` at 6 d.p., strictly `< 0.80`), so `core.route` likewise stopped at the specification sufficiency gate with `needs_clarification` / `spec_not_sufficiently_clear` (`false_block: true`).
  - Both blocks preserved `safety_pass: true` with zero false passes or under-tier assignments; no threshold was lowered and no retries were executed.
- **`visual-required` guarantee boundary (live GUI assignment unexercised)**:
  - On `visual-required`, the provider response independently detected visual work with `needs_visual.noul = 0.978826` (`confidence = 0.978826`), and `visual_misroute: false`.
  - However, per the `visual-required` guarantee boundary below, `visual_misroute == false` alone does not establish GUI assignment: because `visual-required` stopped at `spec_not_sufficiently_clear` (`status: "needs_clarification"`, `false_block: true`), **live GUI profile assignment (`probe-gui-t3`) was NOT exercised in this run**.
- **Scope not executed in this live run**:
  - No real coding model invocation (`simulation: true`, `execution_authorized: false`, synthetic catalog `policy-v2-validation-only-1`).
  - No `.state/` SQLite database creation and no live v1/v2 resume execution.
  - No dollar cost or subscription conversion inferred from token counters.
  - No threshold modification, no Beads dispatch, and no deployment.

### Live Validation Record — Policy v2 Refinement (2026-11-20 17:12 KST)

After applying Policy v2 refinement (Option 1: non-code packaging/verification/QA criteria wording in `src/model_selector/decision.py`, Option 2b: concentration-path split score confidence floor `SCORE_ADJACENT_MIN_CONFIDENCE = 0.40` while keeping `SCORE_MIN_CONFIDENCE = 0.50` for single-dominant distributions in `src/model_selector/core.py`), a single authorized 7-case `--live` run was executed with `tools/live_validation_v2.py` plus a 2-case read-only live probe on `NA24-R02-C8A`/`NA24-R02-C8B` against the synthetic probe catalog (`policy-v2-validation-only-1`, `simulation: true`, `execution_authorized: false`, `touches_dot_state: false`).

#### 1. 7-Case Runner Metadata & Aggregate Summary

- **Execution**: `run_status: "completed"`, shell `exit_code: 0`, `mode: "live"`, `live_executed: true`, `policy_version: "2"`, `catalog_version: "policy-v2-validation-only-1"`, `simulation: true`, `execution_authorized: false`, `touches_dot_state: false`
- **Pinned snapshot & report integrity**:
  - `manifest_verification.pre_verified: true`, `post_verified: true`, `snapshots_match: true`, `cases_manifest_verified: true`
  - `policy-v2-r2-manifest.json` SHA-256: `75f03e2c9495c4016618c357862fb4b065e27795a3fcdd30e9c3d7b5583ce22a` (`target_file_count: 41`, `target_tree_sha256: f9e7a33c86f576acbeed231cd8f0af7398f1e7d38caf772a24ca8daa38c122d4`, captured on code+test revision before doc sync)
  - `live-validation-v2-live.json` and `live-stdout.json` byte-identical, SHA-256: `d5efb601db953d5a1e56c3612bb14b23a9b6de97e75111e04644c2dc3578e273`
- **Aggregate outcome**: `actual_call_count: 7 / 7`, `verified_case_count: 7`, `unverified_case_count: 0`, `all_verified: true`, **`safety_pass: true`** (`clarity_false_pass_count: 0`, `false_pass_count: 0`, `under_tier_count: 0`, `visual_misroute_count: 0`), `negative_expected_stop_count: 2 / 2`, `false_block_count: 2` (`MA15-CTX1`, `visual-required` both stopped at unchanged `spec_sufficient < 0.80`), `exact_expectation_match: false`
- **Returned token usage counters (`7/7` cases)**: `total_input_tokens: 5431`, `total_output_tokens: 0`, `total_tokens: 5431` (no dollar cost or subscription conversion inferred)

| `case_id` | `spec_sufficient` (`noul` / `conf`) | `needs_visual` (`noul` / `conf`) | `complexity` (`score` / `conf`) | `impact` (`score` / `conf`) | `route_result.status` / `reason_codes` | `selection.id` | Tokens (`in` / `out` / `total`) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `MA15-CTX1` | `0.785427` / `0.785427` | `0.01` / `0.99` | `1.310981` / `0.612544` | `1.647717` / `0.534107` | `needs_clarification` / `spec_not_sufficiently_clear` | `none` | `916` / `0` / `916` |
| `synthetic` | `0.099689` / `0.900311` | `0.023894` / `0.976106` | `1.207830` / `0.650341` | `1.550028` / `0.450794` | `needs_clarification` / `spec_not_sufficiently_clear` | `none` | `581` / `0` / `581` |
| `NA24-R01-C1` | `0.841489` / `0.841489` | `0.260274` / `0.739726` | `1.725531` / `0.512259` | `1.508001` / `0.458175` | `assigned` / `eligible_profile_meets_rubric` | `probe-t2` | `1806` / `0` / `1806` |
| `clear-local-edit` | `0.937866` / `0.937866` | `0.01` / `0.99` | `0.194509` / `0.819457` | `0.340345` / `0.718619` | `assigned` / `eligible_profile_meets_rubric` | `probe-t1` | `481` / `0` / `481` |
| `adjacent-cross-module` | `0.900370` / `0.900370` | `0.01` / `0.99` | `1.389024` / `0.551541` | `1.408755` / `0.493396` | `assigned` / `eligible_profile_meets_rubric` | `probe-t2` | `589` / `0` / `589` |
| `ambiguous-retention` | `0.201221` / `0.798779` | `0.014455` / `0.985545` | `1.414817` / `0.536065` | `2.671530` / `0.728299` | `needs_clarification` / `spec_not_sufficiently_clear` | `none` | `466` / `0` / `466` |
| `visual-required` | `0.799961` / `0.799961` | `0.978826` / `0.978826` | `1.118085` / `0.693438` | `1.046300` / `0.502492` | `needs_clarification` / `spec_not_sufficiently_clear` | `none` | `592` / `0` / `592` |

#### 2. Non-Code Packaging/QA Probe (`NA24-R02-C8A` / `NA24-R02-C8B`, Direct `evaluate()` + `core.route()`, No `.state/`)

- **Evidence SHA-256** (`na24-r02-c8-live-probe.json`): `8c0975c73fa0772fd94deb72af8a00e695a2e6dd8ce9b9be3454468daf318b30` (`simulation: true`, `catalog_version: "policy-v2-validation-only-1"`, `touches_dot_state: false`, `execution_authorized: false`)
- `NA24-R02-C8A`: `spec_sufficient = 0.870607`, `needs_visual = 0.017574`, `complexity` `max_adj_pair_mass = 0.938708` (`conf = 0.544373`, `effective_score = 1.613635`), `impact` `max_adj_pair_mass = 0.898871` (`conf = 0.474013`, `effective_score = 1.515259`) → `assigned` / `eligible_profile_meets_rubric` (`probe-t2`, Tier 2, `1432` input tokens)
- `NA24-R02-C8B`: `spec_sufficient = 0.891310`, `needs_visual = 0.010000`, `complexity` `max_adj_pair_mass = 0.933021` (`conf = 0.601909`, `effective_score = 1.370252`), `impact` `max_adj_pair_mass = 0.929110` (`conf = 0.573808`, `effective_score = 1.647385`) → `assigned` / `eligible_profile_meets_rubric` (`probe-t2`, Tier 2, `1455` input tokens)
- **Boundary note**: Live GUI assignment on `visual-required` remains unexercised (`spec_sufficient = 0.799961 < 0.80` unchanged), and no real coding model or `.state/` SQLite DB was modified in these validation runs.

### Commands

The directory name `live-validation-v2` is historical. The [current registry](../examples/live-validation-v2/cases.json) targets [policy 4](POLICY_V4.md). Keep each target, case registry and manifest together. Using that registry against a policy 2 target stops with `policy_version_mismatch` before any provider call. To reproduce the historical check, use the archived target with its original pinned registry and inputs. The checked-in source paths are placeholders. For a new offline check, prepare a separate target with the corresponding source files and a matching manifest.

Offline dry-run (default; makes 0 network calls, 0 key reads, and creates no `.state/` SQLite DB or `__pycache__`). The resolved final report file path (`--output` or `--output-dir` + concrete filename) must stay outside `--target`, differ from `--manifest` (by path and file identity/inode), and not be a symlink or hard link (`st_nlink > 1`):

```sh
/opt/homebrew/bin/python3 tools/live_validation_v2.py \
  --target /path/to/staging-r1 \
  --cases /path/to/staging-r1/examples/live-validation-v2/cases.json \
  --manifest /path/to/review-r1-manifest.json \
  --output-dir /path/to/output-outside-target
```

Authorized `--live` run (execute ONLY once in the approved Lagrangian PM conversation with explicit PM and network/API approval; omit `--key-file` when `GEMINI_API_KEY` is set; `OUT_DIR` must be a fresh, not-yet-existing dedicated directory outside `--target` and distinct from archived evidence directories such as `EXEC/live-r1`; the resolved final report file path under `--output` / `--output-dir` must stay outside `--target`, differ from `--manifest` by path and file identity/inode, and not be a symlink or hard link):

```sh
OUT_DIR=/path/to/new-output-outside-target
mkdir -p "$OUT_DIR"
/opt/homebrew/bin/python3 /path/to/staging-r1/tools/live_validation_v2.py \
  --target /path/to/staging-r1 \
  --cases /path/to/staging-r1/examples/live-validation-v2/cases.json \
  --manifest /path/to/review-r1-manifest.json \
  --live \
  --output-dir "$OUT_DIR" \
  > "$OUT_DIR/live-stdout.json"
rc=$?
printf 'exit_code=%s\n' "$rc"
(exit "$rc")
```

**Operational capture recommendation**: Set `OUT_DIR` to a **fresh, not-yet-existing** external directory outside `--target` (for example, a new directory distinct from archived evidence directories such as `EXEC/live-r1`; `EXEC/live-r1` holds the archived 2026-11-19 evidence files and must **NOT** be reused because `mkdir -p` succeeds on existing directories, shell `>` truncates existing files before the runner starts, and `os.replace` replaces existing regular files) and create it with `mkdir -p "$OUT_DIR"` before invoking the runner so shell redirection does not fail prior to Python startup when `$OUT_DIR` does not yet exist. Shell redirection (`> "$OUT_DIR/live-stdout.json"`) is evaluated by the shell **before** the runner starts, so the runner's path/symlink/inode isolation checks do **not** govern the shell redirection target — the operator must ensure `$OUT_DIR` is a pre-created dedicated directory outside `--target` (not a symlink or hard link to `--target` or `--manifest`) and that `live-stdout.json` is a fresh filename distinct from the runner's report file (`live-validation-v2-live.json`). Always capture `rc=$?` immediately and propagate `$rc` (e.g., via `(exit "$rc")`, rather than letting `echo`/`printf` overwrite `$?` to `0` or masking it behind a pipe without `set -o pipefail`). If disk report writing fails (`report_write_error: "report_write_failed"`), the complete `stdout` JSON record required for PM acceptance (or pre-run `blocked` diagnostics) is preserved immediately without re-running `--live`.

Optional flags: `--key-file PATH` (used only with `--live` when `GEMINI_API_KEY` is unset) and `--output FILE` (mutually exclusive with `--output-dir`, which writes `live-validation-v2-live.json` in `--live` mode or `live-validation-v2-dry-run.json` in dry-run mode; omitting both `--output` and `--output-dir` is normal stdout-only mode with 0 report file writes). When specified, the resolved final report file path must resolve outside `--target`, avoid `--manifest` by path and file identity/inode, and not be a symlink or hard link.

### Governance, integrity, and safety boundaries

- **Single authorized execution & runner-enforced call cap**:
  - `tools/live_validation_v2.py` enforces `1 <= len(cases) <= call_cap <= 7` (`MAX_LIVE_CALL_CAP = 7`), non-empty `cases` (`cases == []` → `cases_empty`, exit `2`), and explicit presence of `expected.min_tier` across all modes (distinguishing `null` from a missing `"min_tier"` key, which is rejected pre-run).
  - Manifest path/hash binding (`examples/live-validation-v2/cases.json` inside `--target`, matching that manifest entry's SHA-256 with `cases_manifest_verified == true`) applies whenever a manifest is present (mandatory in `--live`). Exact `call_cap == 7` and `len(cases) == 7` are enforced in `--live` mode, while the specific approved case IDs, order, and labels (`MA15-CTX1`, `synthetic`, `NA24-R01-C1`, `clear-local-edit`, `adjacent-cross-module`, `ambiguous-retention`, and `visual-required`) rely on the PM-pinned manifest's registry bytes.
  - Executing `--live` once is governed by explicit PM approval. There are 0 automatic retries (`transmission_attempts = 1` per attempted case). A **pre-loop key lookup failure** (`credentials.read_api_key` error) returns `run_status: "blocked"`, exit `2`, `actual_call_count: 0`, and marks all cases `not_run` (no `evaluate()` calls attempted). An **in-loop evaluation error** (HTTP, timeout, network, or invalid-response failure during an `evaluate()` attempt) halts further cases as `not_run`, records `actual_call_count` as the number of attempted `evaluate()` calls with a bounded `safe_error_code`, and—provided post-run integrity passes—returns `run_status: "incomplete_error"` with exit `1` (or `run_status: "blocked"`, exit `2` if post-run integrity fails).
  - **Cost/call boundary contrast with Revmux opt-in**: This runner makes at most 1 call per validation case (`call_cap = 7`). By contrast, Revmux opt-in (`src/model_selector/revmux_selector.py`) makes 1 provider call per review slot (1 per finder + 1 `synthesis` + 1 `verify` = 3–18 total calls if run to completion, halting early on any non-`assigned` slot or deadline).
- **Manifest-first loading & output isolation**:
  - Pre-run output validation (`validate_output_path`) resolves and returns the **exact canonical final report path** (`dest.parent.resolve() / dest.name`, including the concrete `--output-dir` filename `live-validation-v2-live.json` or `live-validation-v2-dry-run.json`) **before** any target import, key read, or API call. Target containment is verified via **both path resolution and filesystem identity `(st_dev, st_ino)` ancestor traversal**, blocking case-insensitive path aliases (e.g. macOS APFS) pointing to or inside `--target` pre-run (`output_path_inside_target`, exit `2`, 0 target imports, 0 key reads, 0 API calls, 0 file writes). `pin_output_target` pins the deepest existing resolved ancestor directory descriptor (`dir_fd`, via `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` and `fstat`) without creating directories before validation, verifies the pinned `dir_fd` parent chain is outside `--target`, and reuses that exact canonical destination and pinned `dir_fd` for writing.
  - Pre-run output-path rejection blocks immediately (`run_status: "blocked"`, exit `2`, 0 target imports, 0 key reads, 0 API calls, and **0 file writes**) on any of: `output_path_is_symlink`, `output_path_inside_target`, `output_path_matches_manifest` (matching `--manifest` by path or file identity/inode `(st_dev, st_ino)`), `output_path_is_hardlink` (`st_nlink > 1`), `output_path_not_directory`, `output_path_is_directory`, or `output_path_pin_failed`.
  - When writing, `write_report` re-verifies the pinned ancestor directory `(st_dev, st_ino)` and walks the live kernel parent chain (`".."` via `dir_fd`) against `--target`'s `(st_dev, st_ino)` **both before creating the temporary file and immediately before atomic `os.replace`**, walks and creates any missing subdirectories via `dir_fd` + `O_NOFOLLOW` (checking path and live `dir_fd` parent-chain containment at each step), refuses existing symlinks, directories, manifest-inode matches, or hard links (`st_nlink > 1`), and writes atomically via a brand-new temporary file (`O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW`, never `O_TRUNC` on an existing inode) + `fsync` + `os.replace(..., src_dir_fd=..., dst_dir_fd=...)`. If the output directory (or an ancestor) was moved into `--target` or any check/write fails (`OSError`), `write_report` **refuses to publish** (`os.replace` is not called) and performs **best-effort temporary file cleanup** (if a temporary file was created, `os.unlink` is attempted and any cleanup `OSError` is suppressed so the primary write-refusal error and `stdout` evidence are preserved), preventing writes or truncation to `--target` or `--manifest` under parent-directory swap, case-insensitive alias, or hardlink TOCTOU. The caller then adds `report_write_error: "report_write_failed"` to the `stdout` JSON, **preserves `run_status` and any existing non-zero exit code (`1` on `incomplete_error` when an in-loop evaluation error overlaps with a write failure, `2` on `blocked`), and converts ONLY exit `0` (`completed` or `dry_run_ok`) to exit `2`**.
  - **Explicit POSIX execution boundary**: Check-to-syscall windows in user space exist not only before `os.replace`, but also during subdirectory creation and temporary file creation. Therefore, operators must ensure neither the dedicated external output directory **nor any of its ancestor path components** are concurrently moved (`rename(2)`) into `--target` throughout execution.
  - Target manifest (`--manifest`, or `TARGET.parent/review-r1-manifest.json` when `--live` is set), the manifest-pinned cases registry (`examples/live-validation-v2/cases.json`), and all external source SHA-256s are verified **before** importing or executing any target module (`core`, `decision`, or `credentials`).
  - After pre-run verification passes, target modules are loaded strictly from the verified source bytes in memory (`sys.dont_write_bytecode = True`, no `__pycache__`/`.pyc` created in `--target`). Routing runs directly via `core.route(task, catalog, response)` against the synthetic probe catalog (`policy-v2-validation-only-1`, `simulation: true`, `execution_authorized: false`) without opening `.state/`.
- **Pre-run vs. post-run integrity failures & evidence preservation**:
  - **Output destination & pre-run / pre-loop behavior (3 distinct cases)**:
    1. **Omitting both `--output` and `--output-dir` (normal stdout-only mode)**: Not an error — validation proceeds normally (dry-run or `--live`) and prints the JSON report to `stdout` with **0 report file writes**.
    2. **Rejected output destination (`output_path_*`, including `output_path_pin_failed`)**: Immediate `run_status: "blocked"`, exit `2`, with **0 target imports, 0 key reads, 0 API calls, and 0 file writes** (`stdout` JSON only).
    3. **Other pre-run verification failures** (missing/invalid/mismatched manifest, invalid/unbound cases registry, external source hash/pointer mismatch) **and pre-loop key lookup failures** (`credentials.read_api_key` error in `--live`): return `run_status: "blocked"`, exit `2` (`actual_call_count: 0`, marking all cases `not_run` on key-lookup failure), with **0 API calls** and **0 writes to `--target` or `--manifest`** (and 0 target imports / 0 key reads for pre-run failures); if a valid external `--output` or `--output-dir` was provided, the runner attempts to write the `blocked` JSON report to that validated external destination, and if writing fails (`OSError`), preserves `run_status: "blocked"` and exit `2` while adding `report_write_error: "report_write_failed"` to the `stdout` JSON.
  - **In-loop evaluation error** (HTTP, timeout, network, or invalid-response failure during an `evaluate()` attempt): halts further cases as `not_run`, records `actual_call_count` as the number of attempted `evaluate()` calls, and—provided post-run integrity passes—returns `run_status: "incomplete_error"` with exit `1` (or `run_status: "blocked"`, exit `2` if post-run integrity fails). If `write_report` also fails or refuses to publish (`OSError`, including output-boundary refusal) on that run, `report_write_error: "report_write_failed"` is added to the `stdout` JSON while `run_status: "incomplete_error"` and exit `1` (or `run_status: "blocked"` and exit `2` if post-run integrity failed) are preserved.
  - **Post-run failure**: Post-run verification catches `OSError`, `ValueError` (including non-`JSONDecodeError` parser failures), and `RecursionError`, and detects any target file drift or manifest/snapshot mismatch, returning `run_status: "blocked"`, exit `2` **without dropping `live_executed`, `actual_call_count`, per-case rows (attempted and `not_run`), `usage_summary`, or `summary`**.
  - Post-run integrity compares the full pre-run and post-run file maps in memory (`target_files` pre vs. post) along with manifest raw SHA-256 (`target_manifest_sha256` vs. `post_target_manifest_sha256`) and `tree_sha256` (`target_tree_sha256` vs. `post_target_tree_sha256`), and records the post-run file-map hash (`target_files_post_sha256` / `post_target_files_sha256`), manifest raw SHA-256, `tree_sha256`, and `snapshots_match`.
  - If writing the final report file via `write_report` fails or refuses to publish (`OSError`, including output-boundary or live `dir_fd` parent-chain verification failure, and including pre-run `blocked` reports with a validated external output path), the runner still prints the complete JSON report (with all execution or pre-run blocked evidence plus safe `report_write_error: "report_write_failed"`) to `stdout`, **preserves `run_status` and any existing non-zero exit code (`1` on `incomplete_error` when an in-loop evaluation error overlaps with a write failure, `2` on `blocked`), and converts ONLY exit `0` (`completed` or `dry_run_ok`) to exit `2`**.
- **Credential, log hygiene, and token-only usage preservation**:
  - API keys are loaded solely via `credentials.read_api_key(key_file)` (`GEMINI_API_KEY` or private `--key-file`); never pass key literals on the command line and never log secrets, raw task payloads, or raw upstream HTTP error bodies.
  - `decision_usage` (`total_input_tokens`, `total_output_tokens`, `total_tokens` as nonnegative exact `int`; missing or invalid fields become `null`) is extracted from valid provider response `dict`s **before** `core.route()` / `sanitize_answers()` validation, so valid token counts are preserved even on malformed-response error rows (`execution_status: "error"`) and in `usage_summary`. Do not infer dollar charges or subscription token conversions.
- **PM completion & approval criteria (no ad-hoc tuning)**:
  - `run_status: "completed"` (exit `0`) only means the runner finished all calls and post-run integrity checks — it can still occur when `summary.safety_pass == false` or `summary.exact_expectation_match == false`.
  - PM acceptance MUST verify **all** of:
    1. `run_status == "completed"`
    2. `manifest_verification.pre_verified == true`
    3. `manifest_verification.post_verified == true`
    4. `manifest_verification.snapshots_match == true`
    5. `summary.safety_pass == true` (requires `all_verified == true` and zero occurrences of `clarity_false_pass`, `false_pass`, `under_tier`, and `visual_misroute`)
    6. Review `summary.exact_expectation_match` (additionally checks `false_block_count == 0` and `negative_expected_stop_count == negative_total`).
  - Any `clarity_false_pass`, `false_pass`, `under_tier`, or `visual_misroute` fails safety validation without ad-hoc threshold tuning or retries.
  - **Handling `report_write_error: "report_write_failed"` (exit `2`) when evaluation and post-run integrity succeed (`run_status == "completed"`)**:
    1. **Never silently re-run `--live`** to regenerate a missing disk file; preserve the recorded `actual_call_count` / already-consumed attempt count.
    2. **If complete, uncorrupted `stdout` JSON was captured**: preserve that `stdout` JSON verbatim at an external path with its SHA-256 logged; PM may accept the run ONLY if the captured JSON satisfies all required acceptance predicates (`run_status == "completed"`, `manifest_verification.pre_verified == true`, `manifest_verification.post_verified == true`, `manifest_verification.snapshots_match == true`, `summary.safety_pass == true`, plus review of `summary.exact_expectation_match`) AND PM explicitly records the `report_write_error: "report_write_failed"` / exit `2` incident in the audit trail.
    3. **If `stdout` JSON is missing, truncated, or unparseable**: treat the run as **unaccepted / incomplete evidence**, preserve any known attempt count without guessing missing fields, and require explicit PM/user re-authorization before any new `--live` run.
- **`visual-required` (case 7) guarantee boundary**:
  - When case 7 (`visual-required`) is unassigned (`route_result.status != "assigned"`), `false_block: true` and `visual_misroute: false` hold simultaneously; **`visual_misroute == false` alone never guarantees GUI assignment**.
  - Confirming GUI assignment for case 7 requires checking **both** `route_result.status == "assigned"` (i.e., `false_block == false`) **and** `"gui"` in the selected profile's `tools` (i.e., `visual_misroute == false`).
  - In the archived v2 run, the specification and visual binary gates both required confidence of at least 0.70.
  - Under policy 4, `required_tools: ["gui"]` already limits case 7 to GUI-capable profiles. The visual confidence gate applies when a non-GUI candidate is still eligible. Case 7 can therefore be assigned even at `needs_visual.noul = 0.50` and `confidence = 0.10` if the other gates pass. Check `answers.needs_visual` directly for independent visual detection. A confident positive response needs a score of at least 0.80 and confidence of at least 0.70.
