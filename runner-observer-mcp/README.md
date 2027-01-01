# Runner observer MCP

## Default stdio mode and shadow evaluator

The default stdio implementation is **shadow-only**. It reads a runner database opened with
SQLite `mode=ro` and `PRAGMA query_only=ON`; it never creates, migrates, locks
for write, or changes the runner schema. It performs no deployment, launches no
server or subprocess at runtime, opens no network socket, sends no email/chat,
and does not push or merge. The shadow evaluator does **no real wake**; every
decision says `real_wake_claimed` is false. Receiver receipt and supervisor
refetch are local milestones only.

For databases with all write bits cleared, Observer reads a private temporary
copy including the WAL. It rejects a source change during copying and removes
the copy when the reader closes. This prevents a query from leaving read-only
sidecars that could block later writes. Live writable stores use SQLite directly.

Delivery runs can report `DELIVER_SYNC`, `DELIVER_PUSH`, and `DELIVER_PUBLISH`.
These states track candidate preparation, repair checks and push, and GitHub
publication respectively. A paused publication needs operator reconciliation.
Check the runner's publication receipt and the live PR before inferring that a
merge took place.

## Opt-in Codex Dots bridge

The separate `dots_gateway.py` adapter implements Streamable HTTP POST and
[OpenAI MCP Events](https://developers.openai.com/plugins/build/mcp-events).
Only this adapter sends signed HTTPS callbacks. Importing it starts no listener.
The deployment host owns TLS, OAuth, origin checks, access revocation and scheduling.

1. Provision the observer variables below with the canonical Lagrangian root and
   a dedicated persistent cursor key. Use the upgraded runner writer for event history.
   Keep the existing 15-minute fallback during validation.
2. Set `OMB_DOTS_SUBJECT` to the unique authenticated Supervisor Dot identity.
   Mount `dots_gateway:create_app()` at the gateway's MCP route. Require HTTPS
   and validated OAuth with a dedicated client or grant restricted to this Dot.
   Set WSGI `REMOTE_USER` from that grant and `wsgi.url_scheme` from verified TLS.
   Strip client-supplied identity headers. A shared user account alone cannot
   distinguish Dots. Use one serial WSGI worker for in-memory run-page cursors.
3. Set `OMB_DOTS_ACCESS_FILE` to a private mode-0600 file holding the allowed
   subject. The host must remove access on revocation or supply a live
   `allowed(subject)` check to `Dots`. Set `OMB_DOTS_CALLBACK_HOST` to the exact
   trusted callback hostname supplied by the integration. Set `OMB_DOTS_STATE`
   to a dedicated mode-0700 directory on encrypted storage outside the checkout.
   Its private SQLite file holds sensitive callback URLs and signing secrets.
   Exclude bodies, keys and URLs from logs. Use a fresh directory on source or
   owner change and retire the previous worker.
4. Rescan the authenticated plugin in Dots and subscribe to
   `runner.approval_recheck` with `{"project":"lagrangian"}`. The subscription
   supplies the destination and signing key. Invoke `python3 -B dots_gateway.py`
   periodically with the same private environment or call `app.tick()` from
   the host scheduler. Each invocation scans current pauses once. It sends
   existing pending waits on first subscription and catches still-pending
   waits after downtime. Resolved pauses are excluded. No protocol replay cursor
   is advertised. Transient failures retry on subsequent ticks, up to six attempts.
   A 2xx confirms receipt only. End-to-end wake requires observation in the Dot.
5. Configure the Dot to fetch `get_run` for each hint, match the occurrence,
   and discard withdrawn or replaced requests. Require fresh independent candidate
   and spec evidence before notifying a user, including live GUI focus impact.
   A hint carries only the project, run ID and opaque occurrence. It cannot
   authorize, resume, or merge. Maintain the fallback until receipt, refetch,
   deduplication and recovery are validated against the actual Dot.

`dispatch.Receiver` is the extension point. A future Muse adapter should use
its own authorized principal, state and delivery ledger. Only Dots is wired
into the current worker. The local shadow store remains independent.

### Mac with Tailscale Serve

The optional `dots_local.py` entry point uses Uvicorn on loopback port 18791.
Mount only `/runner-mcp` through private Tailscale Serve. Set `OMB_DOTS_HOST`
to the Serve hostname, `OMB_DOTS_SOURCES` to the space-separated Tailscale
addresses of this Mac and `OMB_DOTS_KEY` to a private file containing a
dedicated random bearer credential (at least 32 random bytes encoded as
base64url). This service checks the forwarded HTTPS source, host, origin
and bearer before assigning the configured subject. Any process with access
to that credential on the Mac can act as the subject. Keep the key out of
global MCP settings, chat, shell arguments and shared agent environments.
Remove the access file to suspend requests and deliveries.

This local entry point runs the same one-shot scan every 15 seconds while
subscribed. `OMB_DOTS_CALLBACK_HOST=openai-callbacks` restricts callback
hosts to chatgpt.com, openai.com and their subdomains. Prefer an exact
hostname once known. A local client can verify the endpoint without the
cloud subscription service. Use
`python3 -B "$HOME/Library/Application Support/Runner Dots/app/supervisor_client.py" events/list`
with the per-user com.taeyoung.runner-dots LaunchAgent. The client also accepts
`list_runs`, `get_run --run-id ID` and `list_events`. It never requests a
subscription. Confirm a subscription independently before claiming a wake.

## Operator startup

Configuration is trusted local startup input, never a tool argument. Either
pass flags or set the matching environment variable:

| Flag | Environment variable | Meaning |
| --- | --- | --- |
| `--db PATH` | `OMB_OBSERVER_DB` | The single runner SQLite file. |
| `--project-root PATH` | `OMB_OBSERVER_PROJECT_ROOT` | Canonical Lagrangian repository root. |
| `--project LABEL` | `OMB_OBSERVER_PROJECT` | Opaque project label exposed to callers (default `lagrangian`). |
| `--source-generation ID` | `OMB_OBSERVER_SOURCE_GENERATION` | Identifier for this source database generation. |
| `--cursor-secret-file PATH` | `OMB_OBSERVER_CURSOR_SECRET_FILE` | File with at least 32 random bytes (preferred). |
| (no flag) | `OMB_OBSERVER_CURSOR_SECRET_HEX` | Hex-encoded secret for restricted environments. |

`--cursor-secret-hex` is accepted but hidden from help. The principal is pinned
to `Supervisor`; it is not configurable and no caller can override it. Generate
a secret with `python3 -c 'import secrets; print(secrets.token_hex(32))'` and
store the bytes in a `0600` file.

Run with `python3 runner-observer-mcp/server.py --db ... --project-root ...
--project lagrangian --source-generation ... --cursor-secret-file ...`. The
process speaks MCP JSON-RPC over stdin/stdout only. Startup failures go to
stderr and exit non-zero; stdout stays a clean JSON-RPC stream.

## Tools

Exactly three tools are listed:

* `list_runs(project, state?, cursor?, limit?)`
* `get_run(run_id)`
* `list_events(project, after?, limit?)`

`project` must equal the pinned label; a mismatch is `not_found`. `get_run`
takes only `run_id`; the server supplies the pinned project internally. All
unknown arguments are rejected before any database work. In particular,
arguments named `principal`, `identity`, `db_path`, `repo_root`,
`project_root`, `source_generation`, `secret`, `sql`, `path` and unknown keys
return `invalid_params`.

Success responses are MCP `content[0].text` (compact JSON) plus
`structuredContent`. Tool failures set `isError: true` and return
`structuredContent.error.code`.

### Stable error codes

`invalid_params`, `not_found`, `source_unavailable`, `unsupported_schema`,
`deadline_exceeded`, `cursor_expired`, `not_acknowledged`. Messages never
include SQL, paths, or source text.

### Output allowlist

Responses carry `schema_version` 1, `source` (generation and project label) and
`observed_at` in UTC `...Z` form. Run items expose only typed run identifiers,
states, SHAs, model/executor/profile labels, counters, timestamps, liveness,
selection/execution facts, a separate verdict, pause facts, and DONE coverage.
They never expose repository or worktree paths, `context_json`, stdout/stderr
paths, prompts, notes, questions, arbitrary transition reason text, or fields
from other projects. A transition `reason` becomes `reason_code` only when it
is a safe enum-like token; otherwise it is `other`. Malformed required fields
fail closed: malformed runs are omitted from lists and look like `not_found` on
lookup.

Run detail and timestamped event history remain distinct: `get_run` reports the
current row plus its latest attempt, while `list_events` reports immutable
`transition_events` rows ordered by `seq`.

## Safety limits

* **2 seconds per call** including SQLite busy time and compute; SQLite is
  opened with a bounded busy timeout and a progress handler. Exceeding it is
  `deadline_exceeded`.
* Runs page default **25**, maximum **100**; values above 100 are clamped to
  100 consistently, while non-positive/non-integer limits are
  `invalid_params`. Events use the same 25/100 bounds. A cursor fixes the
  scoped snapshot, position and generation; the caller may pass a different
  valid page size when resuming.
* Runs sort by `updated_at DESC, run_id ASC`; events sort by transition `seq
  ASC`. Equal timestamps therefore use `run_id` ascending for runs and
  sequence order for events.
* A run page is a stable snapshot. The snapshot registry holds **32**
  snapshots and evicts the oldest-created; snapshots expire after **15
  minutes**. Restart, eviction, expiry, tampering, or a principal/project/
  filter/generation change yields `cursor_expired`, after which the caller
  takes a fresh scoped snapshot.
* Event cursors are signed and stateless, survive restart with the same secret
  and source, can be used after an empty poll, and yield `cursor_expired` on a
  retention gap or source replacement. The runner writer rotates a project-scoped
  retention marker in the event deletion transaction. Any committed deletion in
  scope expires previous cursors, including a deletion between two empty polls.
  Rolled-back and other-project deletes preserve the cursor. The observer returns
  `unsupported_schema` for event replay until the upgraded writer installs the
  tracker. Start a fresh scoped scan on upgrade. Earlier deleted history cannot
  be reconstructed. Callers resnapshot by omitting `after`.
* Liveness: terminal runs are `historical`; paused runs are `paused`; an active
  run with a dead owner PID is `stale`; a missing/stale/weak heartbeat or no
  matching open attempt is `unknown`; a live owner with heartbeat under **300
  seconds** and a matching open attempt is `running`.
* Evidence expires **120 seconds** after observation. Future evidence,
  mismatched run/occurrence/SHA/fingerprint, and missing proof are suppressed.
* Shadow display requests expire after **300 seconds**. Dedupe keys are
  `(source generation, event id, recipient)` and are consumed only after an
  acknowledgement. Fallback polling, if an operator runs a poller, is every
  **15 minutes**; this package does not change any existing scheduling.

## Shadow evaluator

`events.py` provides the deterministic offline API:

* `evaluate_notification(view, evidence, now=...)` is pure and has no PM/text
  parameter. Missing evidence, a non-actionable pause, a closed run, an
  unauthorized recipient, or mismatched/stale evidence return
  `display: false`.
* `ShadowStore(path)` is caller-owned and separate from the runner database. It
  persists display identity, acknowledgement, receiver receipt, supervisor
  refetch, closure and the last acknowledged event cursor for each generation.
* `ShadowEvaluator(reader, store, provider).observe(project)` re-reads the
  latest run before deciding. A scan cursor advances when the page is durably stored in the local inbox. The acknowledgement frontier stops at the first pending event. Missing evidence is rechecked on later polls.
* A newer pause occurrence, cancellation, source replacement, 300-second
  expiry, or changed evidence closes the earlier request. A historical-only
  transition keeps its occurrence and resolution and leaves `candidate_sha`
  null rather than reconstructing it from the current run row.
* Live GUI pauses report `pending_real_screen_permission` and
  `may_change_foreground_focus`, never a GUI pass.

The trusted host supplies generation, project, recipient, run, pause occurrence, SHA, observation time and the protected-spec fingerprint in Evidence. Each source generation binds to one configured scope and SQLite file identity. There is no MCP tool that
accepts evidence, PM text, or a note, so no caller can manufacture authority.

## Tests

Run exactly:

```sh
python3 -B -m unittest discover -s runner-observer-mcp/tests
git diff --check
```

The tests create temporary SQLite files from `store.SCHEMA_SQL`, exercise the
seven numbered cases through direct function calls (including the stdio
framing function), and never read operational data. They did not modify the
runner database and require no credentials or external services.

On a retention gap, the host explicitly calls `ShadowEvaluator.resnapshot(project)` to get a fresh scoped run page and restart the scan from retained events. Existing inbox, receipt and acknowledgement records are preserved. A replacement database requires a new operator-supplied generation.
