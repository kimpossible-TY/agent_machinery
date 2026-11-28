# Revmux adapter: offline contract v1

Entry point: `src/model_selector/revmux.py`. This separate adapter preserves the
existing `model_selector.cli recommend` and Planner contracts. It generates a
read-only review configuration preview, never a review execution. No provider,
credential reader, shell executor, scheduler, bot setting or assignment database
is used. It has no `--live` option.

## Exact smoke command

From `/Users/taeyoung/Developer/model-selector`:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -m model_selector.revmux \
  --review examples/revmux/review.json \
  --catalog examples/revmux/catalog.fixture.json \
  --inventory docs/model-inventory.json \
  --decisions-file examples/revmux/decisions.fixture.json \
  --body-file examples/revmux/profile-body.md \
  --timeout-seconds 5
```

All paths are inputs. JSON goes to stdout; the adapter writes no files. Only use
the synthetic catalog for this test. Its `available` flags are fabricated and
must not be copied into `config/catalog.local.json` or production configuration.
The real local catalog remains unknown/inactive. Substituting it above exits 2
with `blocked` and produces no profile preview.

## Inputs

`--review` is one JSON object, with closed fields:

| Field | Meaning |
| --- | --- |
| schema_version | Integer 1 |
| review_id | Unique semantic identifier, letters/digits/underscore/hyphen |
| revision | Immutable reviewed scope revision; caller must bind commits/diff and applicable lens/prompt versions |
| preference | Optional balanced (default), quality or economy |
| blocked_quota_groups | Optional list; respected by every slot |
| finders | 1–16 entries, each with unique name, lenses, goal, acceptance and optional requested_effort |
| synthesis, verify | Exactly one object each with goal, acceptance and optional requested_effort |

Lenses: bugs, impl, architecture, quality, docs, tests, comments, adversarial.
`requested_effort` is auto (default) or an exact low/medium/high/xhigh/max value.
Custom lenses and per-group verify overrides are deliberately unsupported in v1.
Empty acceptance yields needs_clarification rather than an assignment.

The adapter constructs existing Selector inputs whose goal includes the review
role and lenses. Slot names are `finder:<name>`, `synthesis`, `verify`. Task IDs
hash review identity/revision, slot, criteria, constraints and review-policy
version. Identical contracts retain IDs; changing scope, lenses, effort or criteria
changes the affected identity. Caller must update revision when source/lens bytes
change: the adapter does not read a diff or lens files itself.

`--decisions-file` is explicitly synthetic:

```json
{
  "schema_version": 1,
  "simulation": true,
  "review_sha256": "canonical hash of the complete review object",
  "decisions": {
    "finder:correctness": {"response": {"answers": "same four-answer shape as examples/decision.json"}},
    "synthesis": {"status": "timeout"},
    "verify": {"status": "needs_review"}
  }
}
```

The response value above is schematic; the checked-in fixture contains complete
valid answers. Compute the binding hash with `model_selector.revmux.digest(review)`
(UTF-8 canonical JSON, sorted keys, ensure_ascii=False, default separators).
A mismatched review hash or an unexpected slot is an input error; a missing slot
becomes needs_decision. An upstream stop may be needs_review, needs_clarification,
needs_decision, unavailable, error or timeout. It contains no invented selection.
Malformed probability distributions, unsupported effort requests and attempted
runtime-permission fields are input errors.

`--catalog` retains the existing catalog schema. `--inventory` uses the existing
inventory schema and must report Codex registry status observed, exact model IDs
and supported efforts. Only codex/local profiles that satisfy repository/shell,
availability, quota and task requirements are eligible. Non-Codex, unobserved or
unsupported-effort entries are excluded with reason codes. Registry observations
are evidence of supported identifiers, not current authentication or quota.

`--body-file` is the UTF-8 **body only**, not the full YAML-front-matter profile.
Its text is copied verbatim after the generated front matter. For installation
integration use the existing approved read-only profile's body, including its
project rules; the synthetic example body is not a replacement for those rules.
The adapter does not rewrite lenses, shared review text or severity bars.

## Review-specific selection policy

Existing confidence/clarity/GUI guards and complexity/impact tier requirements
still apply. This additional policy is provisional operator policy, not a model
benchmark:

| Role/view | Additional minimum tier | Additional minimum effort |
| --- | --- | --- |
| Finder containing bugs, impl, architecture or adversarial | 3 | high; xhigh if complexity/impact score >=2 or level-3 probability >=0.2 |
| Other supported finder lenses | 2 | high |
| Synthesis | 2 | high; xhigh if score >=2.5 or level-3 probability >=0.2 |
| Verify (whole stage) | 3 | high; xhigh if score >=2 or level-3 probability >=0.2 |

The maximum of complexity and impact is used. Floors filter candidates **before**
normal preference ranking, so a cheaper high profile cannot displace a required
xhigh profile even when both have the same tier. An explicit requested effort
below the floor stops with needs_review; an unavailable exact effort stops rather
than substituting one. It never relabels a model's capability or effort in order
to meet a floor. All returned fallbacks satisfy the same filters, but the adapter
never dispatches them. On 429, block the whole account quota group before a new
decision; high to xhigh on the same account is not quota recovery.

## Output and stops

| Exit | status | Meaning |
| --- | --- | --- |
| 0 | fixture_review_only | Complete synthetic configuration preview; never permission to run it |
| 2 | blocked | At least one nonassignment/timeout; profile_preview is absent |
| 1 | error | Invalid/unreadable contract; safe generic reason, no raw input/error echo |

Every output is `simulation: true`, `execution_authorized: false` and
`dispatch_authorized: false`. Results include policy/catalog versions, input,
catalog, inventory, decision-bundle and body hashes; `slots[]` retains the exact
role, lenses, generated Selector input and routing result. Successful slots do
not allow dispatch when another slot blocks. No static fallback is silently
selected: callers must explicitly stop or separately use their already verified
static profile under its own invocation rules.

The only complete result contains `profile_preview` and `profile_sha256`.
The front matter uses Revmux's official `<binary>/<model>:<effort>` strings at
each `agents[].model` and `stages.synthesis` / `stages.verify`. Verify has exactly
one runner shared by all verification groups, never a per-directory model.
Names/lenses are validated and scalar values are quoted as YAML-compatible JSON.
Output records runtime constraints read-only sandbox, max parallel 2 and verify
groups 1; the caller must explicitly retain them when parsing or executing.

`--timeout-seconds` (0 < value <=60, default5) bounds adapter processing after
inputs have been read. Checks before/after each slot discard late selections.
An upstream timeout fixture also blocks the configuration. No subprocess or
network inference runs here; model execution timeouts still belong to Revmux.

## Installed-parser verification (does not start a review)

The installer supplied v0.2.7, source
`3260c28ca3d202783a16d7ff4925a069119c428e`:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src \
REVMUX_TEST_BINARY=/Users/taeyoung/Documents/Codex/2026-11-12/task-2/revmux/vendor/v0.2.7/bin/revmux \
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

The optional real-parser test writes the preview to its own temporary config
tree and invokes only `revmux ... config`. It compares every resolved finder
model/effort/lens and both stage runners, plus sandbox/parallel/verify limits.
Sentinel Codex/Claude executables detect accidental model launches. Nothing is
written to the installer's config, static profile, SOUL or task archive.

This validates syntax and setting resolution, not an actual model's availability,
review quality, live Decisions classification, CLI authentication, bot routing or
end-to-end review execution. Future production enablement requires a separately
reviewed non-fixture decision source and calibrated review examples. Removing a
simulation marker is not a production integration path.
