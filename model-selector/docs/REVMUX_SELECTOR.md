# Revmux → existing Selector decision path (contract 1)

`model_selector.revmux_selector` is a separate, explicitly opted-in decision
path. The existing `model_selector.revmux` fixture CLI and its inputs/outputs are
preserved. Shared changes are an optional rendering label parameter whose
default preserves the previous fixture output exactly, and closing HTTP error
responses before the existing safe error code is raised (the new mock HTTP tests
exposed a ResourceWarning for otherwise unclosed error responses). Planner/recommend inputs,
profile catalogs, bot instructions and the installer's static profile are unchanged.

## Entry point and opt-in

The following describes a **future authorized live invocation**; it was not run:

```sh
cd /Users/taeyoung/Developer/model-selector
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -m model_selector.revmux_selector \
  --decision-source selector \
  --review /path/to/review.json \
  --catalog /path/to/verified-catalog.json \
  --inventory /path/to/observed-inventory.json \
  --readiness /path/to/current-readiness.json \
  --body-file /path/to/approved-readonly-profile-body.md \
  --timeout-seconds 30 --live
```

`--decision-source selector` is required. `--live` is a separate required opt-in
for provider evaluation; omitting it stops before key access or inference.
There is no `--decisions-file` option here: fixture data cannot be relabeled as
a live decision. The old fixture command remains the offline integration path.
No live invocation, readiness collection or profile activation is authorized by
the presence of this example command.

All arguments are read-only inputs and all output is JSON on stdout. No review,
Revmux process, bot call, source edit, profile installation or dispatch occurs.
Preflight checks all slots before reading a key. Once eligible, the adapter uses
the existing `credentials.read_api_key()` default environment/private-file path
and existing `decision.evaluate()` REST implementation. It does not implement a
second provider or use OpenMausBot/Codex authentication as a Google credential.

The provider receives only the existing goal/acceptance/required_tools allowlist.
Goals explicitly include review role and lenses. Profile text, inventory,
readiness claims, source files and catalog are not automatically sent. A caller
must still keep source/credentials out of goal and acceptance text themselves.

## Shared review contract

`review.json` and the profile body follow [the existing contract](REVMUX.md).
There is one slot per finder plus one synthesis and one whole-stage verify slot.
The same role/lens/effort floors, supported Codex IDs/efforts, uncertainty guards,
quota exclusions and stable task identity are reused. No verification-group model
override or runtime permission expansion is added.

The new path uses the existing REST evaluator and pure routing/review policy,
not `cli.recommend`'s SQLite cache. It creates no hidden assignment store: repeated
authorized invocations can repeat provider calls. PM must retain a complete
validated result against its input/readiness/policy hashes if it wants reuse;
durable live resume/cache integration has not been implemented or tested here.
This does not change the existing recommend command's cache behavior.

## Readiness contract

Model-list presence and a catalog `available` flag are insufficient on their own.
`readiness.json` must bind current caller-supplied checks to the exact catalog,
inventory and profile objects. No credential values belong in this file:

```json
{
  "schema_version": 1,
  "simulation": false,
  "catalog_sha256": "digest(catalog)",
  "inventory_sha256": "digest(inventory)",
  "checked_at": "UTC timestamp of checks",
  "expires_at": "UTC expiry timestamp",
  "profiles": [
    {
      "profile_id": "catalog profile ID",
      "profile_sha256": "digest(complete profile object)",
      "checks": {
        "authentication": true,
        "quota": true,
        "repository": true,
        "shell": true
      },
      "evidence_id": "opaque local evidence reference without secrets"
    }
  ]
}
```

The example is a schema illustration, not availability evidence. Hashes use
`model_selector.revmux.digest` (sorted-key UTF-8 JSON, ensure_ascii=False).
UTC timestamps must include a timezone. Lifetime must be positive and at most
one hour; checked_at <= current time < expires_at. Evidence is checked again
after classification, so expiration during evaluation removes candidacy.
Each included profile must also remain available in the catalog and supported
by the observed Codex inventory. Unknown availability is never promoted.
Missing evidence, a profile hash mismatch, or any false check excludes that
profile. Envelope hash/schema errors stop the request.

These are **assertions supplied by a trusted local checker**, not proof of
authentication obtained by this adapter. The adapter does not query accounts,
inspect tokens, validate an evidence reference or discover quota itself. A proper
readiness producer and trustworthy evidence ownership remain a production
integration prerequisite. Checks can become stale before expiry; provider/auth
errors still stop the run. Catalog/readiness marked simulation cannot use the
default live path. Never turn synthetic available/verified flags into evidence.

## Results and failure behavior

| Exit | status | Meaning |
| --- | --- | --- |
| 0 | selector_review_simulation | Injected dependencies/test transport; execution_candidate=false |
| 0 | selector_review_candidate | All slots assigned using eligible verified claims and non-simulation inputs; still not execution authorization |
| 2 | blocked | Missing opt-in, failed preflight, provider/decision/timeout failure, or expired evidence |
| 1 | error | Malformed/unreadable input; no raw input or provider message echoed |

`execution_candidate` is true only on a complete non-simulation success with
current readiness. `execution_authorized` and `dispatch_authorized` always remain
false. Caller/PM must check the whole envelope, not individual assigned slots.
Only complete results expose `profile_preview`/`profile_sha256`; partial results
never generate a profile. Input, readiness, catalog, inventory and body hashes
are recorded, alongside each task input, routing result and safe numeric usage.
Responses are represented by hashes, not raw provider content or credentials.
Read-only sandbox, max parallel2 and verify groups1 remain required at dispatch.

The first uncertain/unclear response, invalid response, timeout, auth failure,
429 or transport error stops evaluation of later slots. There is no retry or
automatic static-profile replacement. Error messages use safe reason codes.
Timeout budgets are passed to the REST adapter and late responses discarded.
The existing REST adapter folds connection timeouts into network failure; the
new adapter treats that as a blocking error, not a successful decision. Its own
elapsed deadline and explicit TimeoutError are reported as timeout.
The time budget starts after CLI inputs have been read; it is not a background
process watchdog. Revmux still owns actual review-process timeouts.

## Mock transport verification — 2026-11-13 KST

Run all tests, including the installed Revmux config-only parser:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src \
REVMUX_TEST_BINARY=/Users/taeyoung/Documents/Codex/2026-11-12/task-2/revmux/vendor/v0.2.7/bin/revmux \
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

69 unittest methods passed: 49 earlier regressions plus 20 transport/readiness
tests. The mock end-to-end test starts from the new CLI argument contract and
uses the actual REST adapter's request serialization, HTTP response decoding,
existing routing, review floors and profile rendering. urllib's opener is replaced
with an in-memory transport and a literal test-only key supplier. No real key is
read and no request leaves the process. Injecting both provider/key dependencies
automatically marks the result simulation and disallows execution candidacy.

Additional tests cover missing live opt-in, simulation input rejection, unknown
availability, model/effort compatibility, quota, missing/failed/hash-mismatched
readiness, stale/future/malformed/overlong evidence, post-evaluation expiry,
uncertain/unclear/invalid decisions, key failure, auth/429/network errors, timeout
and no retry. The non-simulation boolean gate is tested solely with patched
functions and fabricated claims in memory; that is not real availability or live
classification evidence and no such result was installed or dispatched.

The previous fixture CLI output was compared before/after this change and was
identical. The existing parser regression still compares resolved finder/stage
models, efforts, lenses and read-only runtime limits without launching a model.

## Before a real integration test

Still unverified: real Google authentication/classification for these review
tasks, real eligible model/effort/account entitlement and quota, repository/shell
access under Revmux's read-only sandbox, a readiness-producing checker, review
quality/cost calibration, cache/reuse, bot invocation and actual Revmux review
execution. The production local catalog remains unknown/inactive. Neither this
implementation nor its tests activate the installer's profile or bot settings.
An authorized real test must establish current readiness, use bounded reviewed
input, retain the verified static fallback or stop policy, and check requested
versus actual model/effort plus degraded/unverified outcomes in Revmux archives.
