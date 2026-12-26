# Model Selector

Small Python CLI for the Task Planner → Model Selector → PM workflow. Version 0.1
recommends profiles under `POLICY_VERSION = "4"` and persists successful assignments;
it never starts a coding tool, changes an OpenMausBot model, or executes a DAG.

## Run without installing dependencies

```sh
PYTHONPATH=src python3 -m model_selector.cli recommend \
  --task examples/task.json --catalog examples/catalog.json \
  --decision-file examples/decision.json --state .state/fixture-smoke.sqlite3
```

Always pass a fixture-dedicated `--state` database (such as `.state/fixture-smoke.sqlite3`)
for offline fixture runs instead of relying on the default `.state/assignments.sqlite3`, so
simulated fixture assignments are never silently written into the default live database.

Example catalogs are policy examples, **not discovered or benchmarked capabilities**.
Replace model IDs, tool capabilities, tiers, quota groups and availability with verified
local values before production. Unknown availability is excluded. Usage ranks are
ordinal operator estimates, not API dollars or subscription token conversion.

## Shared selection policy

`src/model_selector/selection_policy.py` owns profile eligibility, preference ordering,
pin fallback floors, the local review and math queues, and traversal after quota or
authentication failures. Runner and Math Runner ship generated copies for independent
installation. After editing the source, run `python3 tools/sync_selection_policy.py`
from `model-selector/` and commit both copies. `--check` reports drift without writing.
`runner/test/test_selection_policy.py` checks the copies and exercises all three entry
points with the same catalog. Task scoring, cloud requirements and tier floors still
belong to Model Selector. A configured verifier selection keeps its role, tool and tier
constraints. The generic review queue retains its soft Tier 2 preference.

**Switching from fixture to `--live`:** Use a separate `--state` database for live runs
(for example `--state .state/live-smoke.sqlite3` or `.state/production.sqlite3`).
If you merely replace `--decision-file` with `--live` while reusing the same `task.json`
(`task_id` + input digest) and the same `--state` database, the CLI returns the cached
fixture assignment (`"reused": true`, `"simulation": true`) with **0 API calls and 0 key
reads**. Real Gemini API calls (`decision.evaluate()`) occur only when an uncached task
enters the `needs_decision` path under `--live`.
The key is read from `GEMINI_API_KEY` when set; otherwise it is read from
`~/.config/model-selector/gemini-api-key`. Use `--key-file PATH` for another private
file. The file must be owned by the current user with no group/other permissions
(for example, mode 600); symlinks are rejected. The key value is never a CLI argument.
Only `goal`, `acceptance` and `required_tools` are transmitted (in that exact allowlist
order). These fields can still contain private information; supply an appropriate summary.
Requests have a 30-second HTTP timeout (`timeout=30`), no automatic retry, a 1,000,000-byte
response limit, and no redirects.
The official API was reached during an initial v1 live smoke test on 2026-11-12 after
the offline implementation; an underspecified example returned `needs_clarification`.
This verified authentication and classification, not the production model catalog or Policy v2.

```sh
PYTHONPATH=src python3 -m model_selector.cli recommend \
  --task examples/live-smoke-task.json --catalog examples/catalog.json \
  --live --state .state/live-smoke.sqlite3
```

This sends the synthetic task summary to Google and may incur API charges. The
catalog remains an example; no coding model is executed. Outputs include numeric
`decision_usage` counters when returned by Google (`total_input_tokens`,
`total_output_tokens`, `total_tokens`). Reused assignments retain the
original call's counters, not new usage.

## Policy v4

The [local decision engine](docs/DECISION_ENGINE.md) computes automatic tiers,
review priority and sensitivity after Gemini supplies semantic evidence.
Use `review-queue` to inspect stored recommendations without dispatching any work.

[Hold diagnostics and calibration](docs/POLICY_V4.md) explain the new `diagnostic` and
`spec_gap` fields. The supplemental choice shares the existing recommendation request.
The runner exposes these fields on selector pauses. The separate
[acceptance and EGM commands](../runner/SEMANTIC_REVIEWS.md) have their own opt-in and input scopes.

Only available profiles with the required environment, tools and quota group qualify. Planned Rust builds, CI execution and remote-repository jobs require cloud placement. The local catalog contains no cloud executor. For an explicit eligible profile, the output records `assessment.spec_status = "not_evaluated"`.

Automatic routing validates the provider response before applying these rules.

1. Missing acceptance criteria produce a concrete clarification question. With acceptance criteria present, the sufficiency answer needs confidence of at least 0.70. A positive score of at least 0.80 can proceed. A negative score of at most 0.20 can produce a question when a specific missing decision is identified by a separate question in the same response (positive score at least 0.80 and confidence at least 0.70). Ambiguous, conflicting or unexplained judgments return `needs_review`. The original probes cover conflicting records, retention periods and prerequisite handoff contents. A high-confidence product issue can refine the generic handoff question.
2. Each complexity and impact distribution must concentrate on a single grade (0.70), an adjacent pair (0.80), or a well-supported interior peak, using the existing v2 concentration rules. An adjacent pair qualifies at confidence 0.40 even when it also satisfies another concentration rule. Other qualifying distributions require 0.50.
3. Compute a conservative tier for each axis using the higher of the declared score and its distribution expectation, rounded up with minimum 1. Grade-3 mass of at least 0.20 raises that axis to at least tier 3. The greater axis tier determines profile eligibility. A high impact tier (3 or higher) also recommends independent verification to the PM. The output exposes both axes so the PM can distinguish difficult work from costly failures.
4. After tier filtering, evaluate visual uncertainty only if a non-GUI candidate remains. When the answer affects eligibility, confidence below 0.70 or a visual score strictly between 0.30 and 0.80 requires review. A score of at least 0.80 requires GUI. Explicit tool requirements always apply.
5. Keep the visual decision and apply the deterministic [context floors](docs/DECISION_ENGINE.md#context-floors). These can raise either tier, recommend independent verification or leave no eligible candidate.
6. Order eligible candidates by fallback-only flag, intent list, then the task's generic preference. The local catalog lists coding, research, review, math and documentation preferences. See [the intent table](docs/MODEL_CANDIDATES.md#intent-aware-routing-and-generic-ordering).

Fresh rubric assignments report `assessment.spec_status = "sufficient"`, `minimum_tier`, `requires_gui`, `complexity_tier`, `impact_tier` and `independent_verification_recommended`. All assignments carry `execution_authorized: false`. A fixture decision carries `simulation: true`.

### Resume

The SQLite row stores the original task digest and assignment. During resume, the selected identity must still meet the current hard constraints. Losing eligibility produces `needs_review / stored_assignment_no_longer_available`. The returned fallbacks retain their original order and are filtered using the current catalog and supplied readiness. Original rows, including v1/v2/v3 policy versions and usage counters, remain available for audit. Legacy automatic assignments report `spec_status = "previous_policy"`; inferred GUI and tier constraints can only be rechecked when recorded by the original policy. A changed task input requires a revised task ID.

Immediately before each worker attempt the runner calls `check-candidates` with the current catalog, configured readiness and saved requirements. It also applies its run-local quota blocks and disabled profiles. Its local worker adapters accept local profiles. Cloud work needs a cloud executor.

## Integration and next steps

PM invokes the CLI and consumes `selection`, `fallbacks`, and `reason_codes`. It preserves
the Planner DAG and checks shared file/window conflicts. `agent-desktop` parallel capability
is not artificially serialized by this selector. MCP adapter, catalog discovery, per-task
OpenMausBot model application, outcome recording, and failure reclassification remain
unimplemented. Authentication for OpenMausBot writes must be verified separately.
Sago and Beads are optional future input adapters, not dependencies.

See [POLICY_V2.md](docs/POLICY_V2.md) for the archived Policy v2 contract,
[INTEGRATION.md](docs/INTEGRATION.md) for the Planner handoff, PM result handling, and
legacy resume compatibility, [LIVE_VALIDATION.md](docs/LIVE_VALIDATION.md) for validation
records and the Policy v2 runner, and [tools/live_validation_v2.py](tools/live_validation_v2.py)
for the offline-audited Policy v2 validation script.

References: https://aistudio.google.com/docs/decisions-api
and https://github.com/milind-soni/OpenMausBot/blob/main/docs/mcp-server.md

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 -m unittest discover -s test -v
```

## Dynamic Readiness Overlay (`--readiness`, `resolve-catalog`, `update-readiness`)

To keep static policy in `config/catalog.local.json` cleanly separated from changing runtime
availability and quota cooldowns (`.state/readiness.local.json`, mode `0600`), pass
`--readiness`:

```sh
PYTHONPATH=src python3 -m model_selector.cli resolve-catalog \
  --catalog config/catalog.local.json \
  --readiness .state/readiness.local.json \
  --output .state/resolved-catalog.json

PYTHONPATH=src python3 -m model_selector.cli recommend \
  --task /path/to/selector-input.json \
  --catalog config/catalog.local.json \
  --readiness .state/readiness.local.json \
  --live --state .state/production.sqlite3
```

Runtime execution events only record cooldowns (`--event quota_429 --quota-group ... --blocked-until ...`)
or demote failing credentials (`--event auth_error --profile ...`). Promoting a profile to
`"available"` requires explicit operator or live-probe verification (`--event set-availability --availability available --verified-by operator|live_probe`).
`inventory.py` remains read-only and never promotes availability.

## Installed model candidates

See [local model candidates](docs/MODEL_CANDIDATES.md) for the local model-list
inventory (updated 2026-11-20 for the 15-profile Gemini Hydrogen + Neon scheme,
with Flash, Argon, `hydrogen-xhigh`, and Carbon excluded), supported intents,
shared `google-primary` quota handling, refresh command, and readiness boundaries
(validated with offline Decisions fixtures and local model lists; see
[LIVE_VALIDATION.md](docs/LIVE_VALIDATION.md) for earlier API authentication
evidence). `config/catalog.local.json` holds candidate profiles with
`availability: unknown` until verified profiles are marked `available`; the
smoke-test examples remain unchanged.
