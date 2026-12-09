# Local execution candidates — 2026-12-09

`config/catalog.local.json` defines 18 execution profiles (8 non-Gemini including
`opencode-deepseek-ultrafast`, `opencode-ergo-ultrafast`, and fallback-only
`opencode-ergo`, 6 Gemini Hydrogen, and 4 Gemini Neon) whose model IDs were
observed against the installed tools (updated on 2026-12-09 to add Amazon Ergo
1.0 UltraFast via OpenGateway alongside DeepSeek V4.1 Flash UltraFast, with
dynamic effective-cost ordering during `resolve-catalog`).
`docs/model-inventory.json` records model-list observations from Codex's local
cache, `agy models`, and `opencode models`, while execution readiness across all
listed executors remains `unknown`. Credentials, account identities, cache prompts,
and raw error bodies remain excluded from inventory snapshots.

Refresh the inventory evidence with:

```sh
PYTHONPATH=src python3 -m model_selector.inventory --catalog config/catalog.local.json
```

The inventory uses existing model registries. Codex evidence comes from a local
cache with its own timestamp, `observed` indicates presence of the model ID in
that executor's list (and effort presence for Codex), and OpenCode Gemini models
use `effort: "model-defined"`.

## Initial policy and provisional settings

| Profile ID | Executor / Model | Effort | Tier | Intended use | Quota group |
| --- | --- | --- | --- | --- | --- |
| `codex-luna` | `codex` / `gpt-6-luna` | `high` | 1 | Small changes | `chatgpt-primary` |
| `codex-terra` | `codex` / `gpt-6.1-terra` | `high` | 2 | Normal coding | `chatgpt-primary` |
| `codex-sol` | `codex` / `gpt-6.1-sol` | `high` | 3 | Complex coding, review, math | `chatgpt-primary` |
| `codex-sol-deep` | `codex` / `gpt-6.1-sol` | `xhigh` | 3 | Deep coding / reasoning | `chatgpt-primary` |
| `opencode-deepseek-ultrafast` | `opencode` / `opengateway/deepseek/deepseek-v4.1-flash-ultrafast` | `default` | 2 | Primary Tier 1-2 implementation & lightweight fix worker via OpenGateway (dynamically ordered by effective cost; Tier 3 routes straight to Sol/Neon) | `opengateway` |
| `opencode-ergo-ultrafast` | `opencode` / `opengateway/amazon/ergo-1.0-ultrafast` | `default` | 2 | Promo/dynamic Tier 1-2 implementation worker via OpenGateway (dynamically ordered by effective cost) | `opengateway` |
| `opencode-ergo` | `opencode` / `amazon-bedrock/global.amazon.ergo-1.0` | `default` | 3 | Fallback-only implementation worker (`fallback_only: true`, cost-capped) | `aws-bedrock` |
| `opencode-deepseek` | `opencode` / `opencode/deepseek-v4.1-flash-free` | `default` | 1 | Small documents/configuration | `opencode-free` |
| `agy-hydrogen-low` | `agy` / `gemini-4-hydrogen-low` | `low` | 1 | Routine / simple tasks | `google-primary` |
| `opencode-hydrogen-low` | `opencode` / `google/antigravity-gemini-4-hydrogen-low` | `model-defined` | 1 | Routine / simple tasks (OpenCode fallback) | `google-primary` |
| `agy-hydrogen-medium` | `agy` / `gemini-4-hydrogen-medium` | `medium` | 1 | Routine intermediate fallback | `google-primary` |
| `opencode-hydrogen-medium` | `opencode` / `google/antigravity-gemini-4-hydrogen-medium` | `model-defined` | 1 | Routine intermediate OpenCode fallback | `google-primary` |
| `agy-hydrogen-high` | `agy` / `gemini-4-hydrogen-high` | `high` | 2 | Standard implementation | `google-primary` |
| `opencode-hydrogen-high` | `opencode` / `google/antigravity-gemini-4-hydrogen-high` | `model-defined` | 2 | Standard implementation (OpenCode fallback) | `google-primary` |
| `agy-neon-high` | `agy` / `gemini-4-neon-high` | `high` | 3 | High-tier implementation / analysis | `google-primary` |
| `opencode-neon-high` | `opencode` / `google/antigravity-gemini-4-neon-high` | `model-defined` | 3 | High-tier implementation / analysis (OpenCode fallback) | `google-primary` |
| `agy-neon-xhigh` | `agy` / `gemini-4-neon-xhigh` | `xhigh` | 3 | Deep reasoning / extended analysis | `google-primary` |
| `opencode-neon-xhigh` | `opencode` / `google/antigravity-gemini-4-neon-xhigh` | `model-defined` | 3 | Deep reasoning / extended analysis (OpenCode fallback) | `google-primary` |

Capability tiers, usage ranks, latency ranks, priorities, and `routing_preferences`
are provisional operator settings. Actual cost, latency, and coding performance
require separate project verification.

### Excluded and retired Gemini candidates

The following profiles and model families are **not** current candidates in
`config/catalog.local.json`:

- **Retired Gemini 3.8 Flash (`agy-flash`, `opencode-flash`)**: removed from the
  2026-11-20 candidate catalog; routine tasks route through Hydrogen (`low` /
  `medium`). Only `opencode-ergo` sets `fallback_only: true`.
- **Retired Gemini 4 Argon (`agy-argon`, `opencode-gemini`)**: superseded by the
  Gemini 4 Hydrogen + Neon scheme.
- **Retired Hydrogen `xhigh` (`agy-hydrogen-xhigh`, `opencode-hydrogen-xhigh`)**:
  Tier 3 deep-reasoning and analysis routes now use Gemini 4 Neon (`high` and
  `xhigh`).
- **Excluded Gemini 4 Carbon (`gemini-4-carbon-*`)**: remains excluded from
  `config/catalog.local.json` under the current Hydrogen + Neon candidate policy.

## Intent-aware routing and generic ordering

Standard Planner exports work directly with this selector. `task.routing_intent`
is optional. These are the v3 preferences after hard eligibility and tier filtering.

| Intent | Priority order |
| --- | --- |
| `routine` | `codex-luna` → `agy-hydrogen-low` → `opencode-deepseek` → `opencode-hydrogen-low` → `agy-hydrogen-medium` → `opencode-hydrogen-medium` |
| `implementation` | `opencode-deepseek-ultrafast` ↔ `opencode-ergo-ultrafast` *(live OpenGateway cost order)* → `codex-terra` → `agy-hydrogen-high` → `opencode-deepseek` → `opencode-hydrogen-high` → `codex-sol` → `agy-neon-high` → `opencode-neon-high` → `opencode-ergo` (`fallback_only`) |
| `deep_reasoning` | `agy-neon-xhigh` → `opencode-neon-xhigh` → `agy-neon-high` → `opencode-neon-high` |
| `analysis` | `agy-neon-high` → `opencode-neon-high` → `codex-terra` → `agy-neon-xhigh` → `opencode-neon-xhigh` |
| `review` | `codex-sol` → `agy-neon-high` → `opencode-neon-high` |
| `math` | `codex-sol` → `agy-neon-high` → `agy-hydrogen-low` |
| `documentation` | `opencode-deepseek` → `agy-hydrogen-low` → `codex-luna` |

For matching Hydrogen and Neon effort pairs, `agy` precedes `opencode`.
`routing_intent` applies after availability, `required_tools`, `environment`,
`blocked_quota_groups`, `needs_visual` (`gui`), and Decisions `capability_tier >= tier`
filtering. Partial catalogs (including Revmux-filtered subsets) prioritize the
remaining matching IDs in `routing_preferences`. Explicit `requested_profile`
bypasses classification and applies directly when eligible.

Omitted or unmapped `routing_intent` values and catalogs lacking
`routing_preferences` use the existing generic `preference` ordering (`balanced`,
`quality`, or `economy`). When a catalog configures `"fallback_only": true` on a
profile, `core.py` sorts it behind all other eligible candidates under every
`preference` and `routing_intent` (selected automatically only when fallback-only
profiles alone qualify, or explicitly via `requested_profile`). In
`config/catalog.local.json`, only `opencode-ergo` sets `fallback_only: true` to
prevent automatic AWS Bedrock billing unless explicitly requested.

## Readiness, shared Google quota, and verification boundary

All profiles in `config/catalog.local.json` start with `availability: unknown`
and stay excluded from assignment until PM verifies current authentication,
subscription entitlement, quota, and executor repository/shell access and marks
verified profiles `available`. Model-list observation establishes ID presence;
execution readiness requires separate verification.

All 10 `agy` and `opencode` Gemini profiles (6 Hydrogen and 4 Neon) share
`quota_group: "google-primary"`. After a 429, PM submits a revised request with
a new `task_id` and records `google-primary` in `blocked_quota_groups`,
excluding all Gemini profiles across both `agy` and `opencode` from selection
and fallbacks. When no independent profile (`chatgpt-primary`, `opengateway`, `aws-bedrock`, or `opencode-free`)
qualifies, routing returns `unavailable`.

Effort `model-defined` and `default` indicate omitting a separate effort flag
until the executor adapter validates supported syntax. GUI and Cloud execution
profiles remain absent here; local profiles apply to repository/shell tasks
only and preserve the Mac rule forbidding Rust builds.

## Calibration and verification boundary

Existing examples, classification thresholds, Planner input contracts, public
profile identity fields, output shapes, and reason codes remain intact. Verification
for this policy rests on the 2026-11-20 local model-list observations and offline
Decisions fixture tests. Earlier API authentication checks are documented in
[LIVE_VALIDATION.md](LIVE_VALIDATION.md).

Representative task labeling supports threshold calibration, while live assigned
routing and actual OpenMausBot task dispatch each remain separate verification
scopes requiring their own checks.
