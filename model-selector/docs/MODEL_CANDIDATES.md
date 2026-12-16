# Local execution candidates — 2026-12-15

The [local catalog](../config/catalog.local.json) has nine execution profiles for four model families.
The profile ID identifies an executor, model, effort and quota group. The family identifies the
underlying model when choosing an independent reviewer.

| Profile | CLI model | Effort | Tier | Quota group |
| --- | --- | --- | --- | --- |
| `opencode-ember` | `meta/muse-ember-1.1` | default | 2 | meta-api |
| `opencode-deepseek-eco` | `opengateway/deepseek/deepseek-v4.1-flash-eco` | default | 2 | opengateway |
| `codex-sol-62` | `gpt-6.2-sol` | high | 3 | chatgpt-primary |
| `codex-sol-62-deep` | `gpt-6.2-sol` | xhigh | 3 | chatgpt-primary |
| `opencode-openai-sol` | `openai/gpt-6.2-sol` | default | 3 | openai-api, fallback only |
| `agy-neon-high` | `gemini-4-neon-high` | high | 3 | google-primary |
| `opencode-neon-high` | `google/antigravity-gemini-4-neon-high` | model-defined | 3 | google-primary |
| `agy-neon-xhigh` | `gemini-4-neon-xhigh` | xhigh | 3 | google-primary |
| `opencode-neon-xhigh` | `google/antigravity-gemini-4-neon-xhigh` | model-defined | 3 | google-primary |

For migration, replace pins to `codex-sol` and `codex-sol-deep` with `codex-sol-62` and
`codex-sol-62-deep` after checking each new route. Old Sol readiness records stay
bound to 6.1. Recheck both profiles before enabling them.

Eco is an OpenGateway alias. Its ID does not pin a dated checkpoint. Register
`deepseek/deepseek-v4.1-flash-eco` under the existing OpenCode `opengateway`
provider before probing. Keep authentication in the provider configuration.
The OpenCode OpenAI API route may incur charges. It follows all eligible primary
profiles, requires its own availability check, and shares the Sol family with Codex.

## Intent-aware routing and generic ordering

Set `routing_intent` on the Planner task for predictable routing. Tools, environment,
readiness, cooldowns, visual requirements and risk floors filter candidates first.
Tier 2 profiles can satisfy minimum Tier 1 requirements. An explicit verifier
`allowed_tiers` list is an exact set, so `[2]` cannot fall through to Tier 3.

| Task intent | First choice | Next family |
| --- | --- | --- |
| `routine`, `documentation` | Ember | DeepSeek Eco |
| `implementation` | DeepSeek Eco | Ember |
| `debugging`, `review` | DeepSeek Eco | Sol |
| `refactoring` | DeepSeek Eco | Neon |
| `math`, `deep_reasoning` | Sol | Neon |
| `analysis`, `structure` | Neon | Sol |
| `gui_verification` | Neon | DeepSeek Eco |

With `infer_intent` enabled, a missing intent uses local Korean and English goal
hints and defaults to `implementation`. The selected intent appears in
`assessment.routing_intent`. Explicit intent takes precedence. An unmapped intent
uses generic preference order. No extra model call is made. A `requested_profile`
must be eligible at assignment and on cache lookup. For math, including math
inferred from the goal, a pin selects the initial worker. If it becomes unavailable
during dispatch or retry, the runner may switch providers within the assigned
fallback list. Peers must still meet the original tier floor, tools, environment
and readiness requirements. Paid fallback-only profiles cannot enter this pinned
fallback list. A cooling pin at assignment waits for its reset. If an old
assignment loses its profile or model identity, the selector returns `needs_review`.
Issue a revised task ID for a new assignment.

## Verifier routes

`routing_preferences[role]` sets the verifier pool. `verifier_routes[role]` maps each
strategy or `strategy.substep` to an ordering from `routing_preferences`. The task intent
can override the default ordering. All substeps draw from the role's eligible candidates.
The runner records recommended IDs in `verifier_selections` and actual dispatches in
the attempt history. An explicit pin remains fixed.

For standalone reviews, `verifier-candidates --routing-intent` accepts the original
domain. When no domain was supplied, the runner can pass a user or Planner goal to
`--goal-stdin` for the same local inference as worker selection. The goal stays
out of the selector command line. Protected merge reviews omit both hints.

| Check | Preferred family |
| --- | --- |
| Standard tester, document audit | Ember |
| Isolated tester, standard code review | DeepSeek Eco |
| EGM comprehension, style | Ember |
| EGM zoom-out, structural | Neon |
| EGM design | Sol |
| EGM implementation-readiness, codebase-details | DeepSeek Eco, or Sol for math |
| Deep Finder 1 (correctness, regression) | Sol xhigh |
| Deep Finder 2 (design, duplication) | Neon xhigh |
| Synthesis | Sol xhigh, or Neon xhigh for analysis and GUI verification |

Math takes priority for testers and standard audits. A known worker family is
deprioritized for standalone verdicts and synthesis. Each Finder and each Goldfish
lens retains an independent context. See the [runner guide](../../runner/README.md)
for grade constraints, preflight checks and clean-pass synthesis rules.

Inspect the live readiness overlay without launching a worker or a reviewer.

```sh
PYTHONPATH=src python3 -m model_selector.cli verifier-candidates \
  --catalog config/catalog.local.json --readiness .state/readiness.local.json \
  --role docs-auditor --strategy egm-docs --routing-intent math \
  --tool repository --tool shell --tier 2 --tier 3
```

## Readiness and verification

Static availability is `unknown`. Registry observations alone never activate a profile.
Verify the exact CLI route before using `update-readiness`. A 429 on `google-primary`
blocks all Neon efforts on both executors. An auth failure disables the affected
profile. Exhaustion within the allowed set pauses or blocks execution.

```sh
PYTHONPATH=src python3 -m model_selector.inventory --catalog config/catalog.local.json
```

The local worker profiles advertise repository and shell access. GUI verification
uses the runner's separately controlled tools. Cloud-only tasks still require a
cloud executor. The routing priorities are operator choices, subject to workload
validation. See [historical validation](LIVE_VALIDATION.md) for earlier checks.
