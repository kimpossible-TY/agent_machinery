# Runner observer MCP

## Implementation contract

1. Given a stdio initialize/tools/list/tools/call request, implement MCP JSON-RPC with exactly list_runs(project,state?,cursor?,limit?), get_run(run_id), list_events(project,after?,limit?). Supervisor identity, allowed Lagrangian canonical root, single DB file, source generation and cursor secret come only from trusted local startup configuration. Reject caller identity overrides, SQL, paths and unknown arguments. Missing and out-of-scope run IDs both yield not_found.

2. Given synthetic SQLite matching store.py, query in read-only mode, pin canonical project (legacy row only on exact trusted repo root), enforce scope before pagination/lookup. Allowlist typed enums/IDs/SHA/model, no free text, paths, stdout, prompts, notes, or other projects; malformed fields fail closed. Missing source returns source_unavailable, incompatible schema unsupported_schema, enforce 2s per call including SQLite busy/compute deadlines with deadline_exceeded. Responses have schema_version 1, source and observed_at UTC.

3. For 26 scoped runs default 25, max 100; stable snapshot ordered updated_at DESC then run_id ASC even if new writes arrive. Use bounded in-memory snapshot registry; expire at 15min or eviction/restart -> cursor_expired then take new snapshot. Scoped opaque cursors hide other-project counts/seq, reject tamper, principal/project/filter or generation changes. Events ordered by transition seq, persisted cursor usable after restart with same secret/source, retention gap or replacement -> cursor_expired and resnapshot; paginate and resume after last delivered item, including empty polls.

4. Given model_select only show selected/planned; exec/verify attempts show actual model, stage, status plus verdict separately; closed attempt -> historical; active with dead owner -> stale; weak/missing/old heartbeat -> unknown, fresh live owner and matching open attempt -> running. Preserve raw state and time, candidate SHA, retries, pause kind, blocked/failed/cancelled; DONE reports recorded SHA and coverage incl missing verdicts, no inferred passing tests. Distinguish quota/resource/input/external evidence from actionable authorization.

5. Replay synthetic Paged Reader transitions 5636 selected, 5637 executing, 5638 blocked with timed_out exec. Studio background attempt ok/verdict blocked + pending live_gui yields pending real screen permission and may_change_foreground_focus, never GUI pass. Flow pending protected spec has SHA A+fingerprint F: PM B, absent current candidate proof, stale/different SHA or fingerprint -> suppress. Only current actionable pause with trusted fresh matching candidate evidence can be shown; PM text never grants authority. Inputs may be injected by trusted host only and missing proof defaults to suppression.

6. Given offline transition sequence, shadow evaluator consumes and dedupes (source generation,event id,recipient) only after acknowledgement; recheck latest run before displaying, require same pause occurrence and authorized recipient; retries after lost ack idempotent; newer attempt, cancel, replacement, expiry or changed evidence closes prior request. If source has only a historical transition, retain occurrence/resolution without reconstructing historical SHA from current row. Treat receiver receipt and supervisor refetch as separate milestones; no real wake claimed. Provide deterministic offline API/tests simulating crash/restart and out-of-order notifications. Document controls, fallback polling every 15min and limits; no change to existing scheduling.

7. Run python3 -B -m unittest discover -s runner-observer-mcp/tests and git diff --check. Assert concrete expectations above using locally created temp fixtures; no operational data. Use actual schema and MCP format. All choices about internal code layout/encoding are delegated; the specified API, bounds, tie-break, expiration, handoff and fail-closed behavior are fixed.

## Operator inputs and offline handoff

No prerequisite external integration. The schema is in `runner/src/omb_runner/store.py` and the field producers in `state_machine.py`. Trusted startup supplies a database path, canonical Lagrangian path, a source generation identifier and a persistent secret of at least 32 random bytes. Pin the sole principal to Supervisor. Never read the live database during development or tests.

For a current approval, a trusted host-side evidence provider must supply run ID, pause occurrence, current candidate revision, observation time and, for protected specs, the fingerprint. Evidence expires 120 seconds after observation. Reject future evidence, mismatched scope, event, SHA or fingerprint. If nothing supplies current evidence, emit no actionable notification. No PM or caller-controlled argument may stand in for the provider.

Use the largest committed transition sequence for each run to identify the pause occurrence. Equal timestamps use sequence order. Repeated deliveries of one occurrence have one display identity. Persist shadow receipt and refetch/checkpoint state in a separate caller-owned local store while offline; keep the last acknowledged cursor and dedupe state for the source generation, including across process restart. Source reset or retention gap requires an explicit fresh scoped snapshot. Never alter the runner database. A stale cursor must not silently skip unavailable history.

Snapshot registry limit 32; evict oldest-created on overflow. Clamp page size above 100 or return invalid_params consistently. Errors carry stable codes only. Model and run identifiers may be ordinary safe labels but never use arbitrary free text as output. Runnable status requires a matching open attempt, heartbeat less than 300 seconds old and a live local owner PID. Return recorded attempt facts even when liveness cannot be established. Timestamped event history and current run details have distinct meanings.

## Status: shadow-only

This implementation is **shadow-only**. It reads a runner database opened with
SQLite `mode=ro` and `PRAGMA query_only=ON`; it never creates, migrates, locks
for write, or changes the runner schema. It performs no deployment, launches no
server or subprocess at runtime, opens no network socket, sends no email/chat,
and does not push or merge. The shadow evaluator does **no real wake**; every
decision says `real_wake_claimed` is false. Receiver receipt and supervisor
refetch are local milestones only.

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
  retention gap or source replacement. Callers resnapshot by omitting `after`.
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
  latest run before deciding, returns decisions without advancing the cursor,
  and advances only through `acknowledge`.
* A newer pause occurrence, cancellation, source replacement, 300-second
  expiry, or changed evidence closes the earlier request. A historical-only
  transition keeps its occurrence and resolution and leaves `candidate_sha`
  null rather than reconstructing it from the current run row.
* Live GUI pauses report `pending_real_screen_permission` and
  `may_change_foreground_focus`, never a GUI pass.

The evidence provider is a trusted host-side object. There is no MCP tool that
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

## Integration acceptance cases

1. Public tools/call list_events returns ordered stable opaque event IDs instead of global seq/attempt IDs; public get_run/list_runs recursively replace global seq, pause occurrence, attempt identifiers with scoped opaque identities or omit them. Reject integer after at public boundary. No decoded public cursor field reveals a global counter. Implement scoped event cursor anchor e.g. public scoped run ID, timestamp and HMAC of seq+source+scope+event identity, resolve only scoped matching rows; keep trusted shadow numeric iteration internal. Remove global gap query disclosing unrelated deletions. Missing scoped anchor, replaced source or changed principal/root/filter -> cursor_expired. Empty poll cursor continues correctly.

2. Freeze row contents for later list pages via a consistent SQLite read transaction and bounded immutable projected snapshots or equivalent. Later-page changes to run state, attempt or verdict must not alter first snapshot. Prevent unrelated project disclosure on rescope. Bind cursors to DB identity and registered root even with reused generation/secret. Test an in-place filter override on unfiltered cursor, an unrelated event inserted/deleted, replacement DB and snapshot update.

3. ShadowEvaluator.observe must persist a contiguous source checkpoint per project/generation/recipient, one event at a time, preserving idempotent delivery. Process/advance non-actionable events (including malformed rows) so full pages of ordinary transitions do not starve following approvals. Never advance past an unacknowledged display; match exact event seq and run to latest pause before constructing a display. Historical events retain only occurred/resolved metadata, never attach current evidence to old pauses. Suppressed no-proof active requests must be re-evaluated on later polls for fresh proof. Out-of-order ack cannot skip prior work. Test with limit=1, old interleaved pauses, cancel before delivery, restart and delayed evidence.

4. Use real producer names from state_machine.py: awaiting_authorization=execution authorization, worker_needs_input=input, resource_conflict=resource, awaiting_external_gui_verification=external evidence, needs_review/decision/clarification never generic approval. Unknown reasons fail closed. Real verdict fail and blocked remain distinct; preserve selected and all real attempt models/stages needed for retry/fallback, select explicit candidate from merge_candidate when present and report tested SHA scope. Absent pending_spec_approval.sha must suppress; do not fall back to row current_sha. Bind trusted evidence to source generation, project, principal, run and exact occurrence. At refetch recheck fresh proof including fingerprint and require prior receipt. Close expired or superseded displays. Whitelist reason/step names; reject relative/absolute filesystem paths disguised as labels while allowing valid provider/model labels.

5. Regression tests at public JSON-RPC boundary and ShadowEvaluator must demonstrate each above alongside earlier fixture tests. Before finishing run python3 -B -m unittest discover -s runner-observer-mcp/tests and git diff --check. Update README with actual behavior. No policy changes.
