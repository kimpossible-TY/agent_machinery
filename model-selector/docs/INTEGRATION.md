# Task Planner → Model Selector → PM, policy v4

Planner handoff: `~/Developer/task-planner/docs/CONTRACT.md`.
For each `handoff.tasks[]`, pass its `selector_input` unchanged to this CLI. Keep
the surrounding DAG, `bead_id`, verification steps, project root, resources and
Beads status in the PM's handoff. The selector does not update these fields.

## CLI invocation

Run from `$AGENT_MACHINERY_ROOT/model-selector`:

```sh
PYTHONPATH=src python3 -m model_selector.cli recommend \
  --task /path/to/selector-input.json --catalog /path/to/verified-catalog.json \
  --live --state .state/production.sqlite3
```

`--live` uses the Google API and can incur charges. It reads the locally configured
key without taking a key value in the command line. Only `goal`, `acceptance`, and
`required_tools` are sent to `decision.evaluate`. Do not copy keys into bot
profiles, prompts, task JSON, transcripts or logs. No MCP endpoint is implemented
yet; PM can use this CLI through its permitted shell tools.

For catalogs with multiple OpenGateway models, refresh the price cache explicitly
before routing. Run this from the same directory as the example above.

```sh
PYTHONPATH=src python3 -m model_selector.cli sync-opengateway-pricing \
  --catalog /path/to/verified-catalog.json --readiness .state/readiness.local.json --force
```

The default cache is `opengateway_pricing.local.json` beside the readiness file.
Without `--readiness`, sync writes `.state/opengateway_pricing.local.json`.
Pass the same readiness path to `recommend` and `resolve-catalog`, or provide
`--pricing-cache` pointing at the file written by sync (override with `--cache`).
These readers do not fetch prices. If the cache is missing, expired, incomplete,
or unspecified, the catalog's normal order applies within the same tier,
subject to routing preferences and availability.

Optional `--readiness <PATH>` merges runtime availability overrides and active
`quota_groups` cooldowns (`blocked_until > now`) over `--catalog` without mutating the
static catalog file; `resolve-catalog` emits the same merged snapshot for
`task-planner preflight --catalog`, and `update-readiness` records `quota_429` cooldowns,
`auth_error` demotions, or explicit operator-verified `set-availability` updates using
`flock` + atomic replacement. `inventory.py` never promotes availability.
A successful `update-readiness` response contains `status`, `schema_version`,
`updated_at`, `availability_seq` (the profile's sequence after the write, or
`null` when the event has no target profile or does not change the target's
availability sequence, e.g. `quota_429`/`clear-cooldown` with `--profile`),
`applied`, and `stale` (`applied:
false` with `stale: true` means a newer availability change already superseded
the event, so the row was left untouched). If the readiness lock cannot be
acquired within the timeout, the command exits 1 with
`{"status": "error", "reason_codes": ["readiness_lock_timeout"]}`; other
failures use `invalid_input_state_or_provider_failure`. Callers may retry the
same event after a lock timeout.

The example catalog is for smoke tests only. Confirm each model ID, effort,
executor, tool support, quota group, availability and environment before using
real assignments. Policy tiers/ranks are manual configuration, not measured
model capabilities. Unknown availability excludes a candidate.

## Result handling (`task-planner pm-packet` compatible)

Selector `status` values remain strictly `{"assigned", "needs_review",
"needs_clarification", "needs_decision", "unavailable", "error"}` as required by
`task-planner pm-packet`:

| Exit | Status | `reason_codes` | PM action |
| --- | --- | --- | --- |
| 0 | `assigned` | `user_selected_profile`, `eligible_profile_meets_rubric` | Read `selection`, `fallbacks`, `deferred_fallbacks`, and `candidate_order` (`policy_version: "4"` on new assignments, original version on cache hits). Verify DAG readiness and dispatch eligibility separately. |
| 2 | `needs_clarification` | `missing_acceptance_criteria`, `spec_not_sufficiently_clear` | Forward the returned `clarification_question` to the requirement owner. A changed task needs a new `task_id`. |
| 2 | `needs_review` | `spec_sufficiency_uncertain`, `low_confidence_binary`, `visual_uncertain`, `score_distribution_missing`, `score_distribution_uncertain`, `uncertain_decision`, `stored_assignment_no_longer_available` | Inspect uncertain binary/score classification, missing distribution, or unavailable cached assignment. Do not silently pick a model. |
| 2 | `unavailable` | `stored_assignment_cooling` | Wait for the earliest `quota_resets` timestamp and recheck the saved assignment. |
| 2 | `unavailable` | `requested_profile_not_eligible`, `no_available_eligible_profile`, `no_profile_meets_decision_requirements` | Resolve capability tier, `gui`/tool, environment, or quota constraints. |
| 2 | `needs_decision` | `decision_required` | Run an authorized `--live` evaluation or explicitly select an eligible `requested_profile`. |
| 1 | `error` | `invalid_input_state_or_provider_failure` | Inspect input/configuration/state/provider connectivity. Do not dispatch. |

### Interpreting a hold

For a new evaluation, inspect `diagnostic.axes` and `diagnostic.action` before escalating.
`omb-runner status --run-id ID` exposes the paused selector output under `selector_diagnostic`.
`diagnostic.suggested_question` is optional guidance. Only `needs_clarification` carries a
formal `clarification_question`. Follow the existing status and eligibility rules even when a
second opinion is confident. See [Policy v4](POLICY_V4.md) for category meanings and calibration.

### Interpreting an assignment

Read `assessment.spec_status` alongside `status`. Explicit selections have `not_evaluated`; rubric assignments have `sufficient`. High-impact rubric assignments include an independent-verification recommendation. PM retains the decision on verification and authorization. Review the [v4 evaluation order and resume rules](../README.md#policy-v4).

`check-candidates --packet FILE --catalog FILE [--readiness FILE] [--now EPOCH]` rechecks the saved public profile identities, task constraints and recorded tier/GUI requirements against current availability. The packet contains `task` (Selector input), `assessment` (saved assignment assessment, or an empty object for legacy rows), and `candidates` (the selected profile followed by its fallbacks). Set `"include_quota_resets": true` to receive `quota_resets` and pass `"runtime_cooldowns": {"group-id": 1800000000}` with absolute Unix seconds per quota group. Successful output contains eligible `candidates` in dispatch order, possibly empty, plus `execution_authorized: false` and `candidate_families` (profile id to family for active candidates that declare one). Packets may also carry `assigned_worker_ids` / `assigned_workers`, `disabled_profiles`, and `preferred_worker`, which bound which stored candidates may be re-authorized. When `"include_quota_resets": true`, output also contains `cooldowns` (each cooling candidate's `id`, `quota_group`, and `until`) and `quota_resets`. Explicit pins retain priority. Current fallback-only routes follow regular routes, preserving saved order within each group. Use the execution-time result before launching a worker. After a quota error exclude the affected quota group across executors.

Explicit pins must be available when assigning or reusing an assignment. For automatic math assignments, `selection` identifies the first currently eligible route in `candidate_order`. A recovered regular route takes priority over temporary paid fallbacks. On cached assignment reuse, a readiness outage of any assigned profile permits only previously authorized regular peers. If only paid alternatives remain, return `needs_review`. The stored assignment stays unchanged. `fallbacks` contains currently eligible alternatives. `deferred_fallbacks` contains authorized alternatives that are cooling down, in `candidate_order` order. When deferred fallbacks are present, `fallback_order` lists the `candidate_order` ids excluding the current `selection` (including deferred ids). Recheck all three groups before dispatch in the saved `candidate_order`, including the selection. Preserve explicit pins and pass authorized peer IDs in `assigned_fallback_ids` for a pinned math task. If no candidate is eligible, use the earliest eligible recovery time in `quota_resets` (or each deferred id's `deferred_fallback_resets` timestamp) and recheck at that time; transient cooldowns are not part of the task identity or `blocked_quota_groups`. A cooldown does not authorize a lower tier.

For decision-engine assignments, `review_checksum` covers the candidate identities and order in that particular representation, including the deferred list and timers when present. The stored record covers the complete assigned pool. The response checksum is recalculated after filtering for current availability. Validate each independently with the original task digest. A checksum detects accidental mismatches and grants no execution authority.

### Checking model performance against execution evidence

Runner saves the assignment assessment with the run. The `exec` attempt records the profile actually dispatched, which can differ from the initial selection. To find comparable work, use the read-only query below on a consistent runner database snapshot. Each row identifies a task and starting revision with successful worker attempts by at least two distinct profiles. Inspect their verifier and gate evidence before counting accepted results, and account for retries and work already performed on each attempt. An empty result provides no paired estimate.

```sql
SELECT r.selector_task_id, r.base_sha, COUNT(DISTINCT a.profile_id) AS profiles
FROM runs AS r
JOIN step_attempts AS a USING (run_id)
WHERE a.step_name = 'exec' AND a.status = 'ok'
  AND r.selector_task_id IS NOT NULL
GROUP BY r.selector_task_id, r.base_sha
HAVING COUNT(DISTINCT a.profile_id) >= 2
```

For prospective calibration, run the same task on independent copies of one starting revision, with the same acceptance criteria, tools and independent verification. Record each actual profile, both assessment axes and the first-attempt verification result, including failed and unverified attempts. Compare outcomes within the same tasks before changing the catalog's capability tiers.

## Revmux read-only compatibility

`src/model_selector/revmux.py` and `src/model_selector/revmux_selector.py` are
read-only review preview/adapter modules outside the general Policy v2 change scope.
They retain `POLICY_VERSION = "revmux-review-1"` and their existing slot/envelope
contracts (including envelope/slot statuses such as `timeout`, `blocked`,
`fixture_review_only`, `selector_review_simulation`, and `selector_review_candidate`,
which are distinct from the `task-planner pm-packet` general Selector status set).
Under Revmux opt-in (`--live`), `revmux_selector` makes **1 provider call per review
slot** (1 per finder + 1 `synthesis` + 1 `verify` = **3–18 total calls** if run to
completion, halting early on any non-`assigned` slot or deadline), which is distinct from
the fixed 7-case Policy v2 validation runner (`tools/live_validation_v2.py`, `call_cap = 7`).
See [REVMUX.md](REVMUX.md) and [REVMUX_SELECTOR.md](REVMUX_SELECTOR.md).

## Historical verification of v2

Policy v2 (`POLICY_VERSION = "2"`, see [POLICY_V2.md](POLICY_V2.md)) is verified by
offline unit/integration tests (`PYTHONPATH=src python3 -m unittest discover -s tests -v`),
`task-planner pm-packet --allow-simulation` compatibility checks, and dry-run
validation via `tools/live_validation_v2.py`. Live Policy v2 Decisions API validation runs (2026-11-19 initial Policy v2 and
2026-11-20 Policy v2 refinement) are recorded in [LIVE_VALIDATION.md](LIVE_VALIDATION.md).
The earlier 2026-11-12 v1 live check verified key-file authentication and two Google
classifications (`needs_clarification` and `needs_review`). OpenMausBot per-task model
application has not been tested by this project.
