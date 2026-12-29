# OpenCode stream laws

[The runner contract](README.md) requires a completed response from the parent
session. The direct adapter, worker file reader and verifier snapshot use
`OpenCodeStreamReducer` to make that decision. Bounded readers continue with
the same reducer at a record boundary. `opencode_records.py` owns byte-level
record validation and bounded session extraction. `opencode_state.py` defines
message identity, provisional diagnostics and transition results used by the
reducer.

## Framing and ownership

- JSONL records are delimited by LF. A final snapshot can consume a complete
  record without a trailing LF. A live verifier snapshot waits for LF. Blank
  lines are skipped and Unicode line separators inside strings are data.
  Lines within an outer JSON array cannot establish a session or emit a
  diagnostic as independent events.
- Ordinary records, standalone envelopes and oversized child-record proofs
  use the same JSON validator. The root object counts toward the 512-container
  limit. Numeric syntax and the runtime integer digit limit apply before
  attribution. Malformed UTF-8 is rejected before decoding or diagnosis. JSON
  escapes can represent lone surrogates. IDs containing those escapes are
  compared before sanitizing outward-facing values.
- Duplicate members follow the JSON decoder's last-wins rule. Session-key
  precedence applies after duplicates are resolved. The oversized scanner
  retains only bounded identity fields. An uncaptured winning field makes
  attribution ambiguous, so the reader cannot skip that record as foreign.
  A later duplicate can replace an uncaptured field.
- Resume supplies an established owner. Otherwise the first non-error
  `step_start` with a concrete session in the observed, contiguous prefix
  establishes it. A genuine unread range permanently closes discovery and
  discards any partial record and response. A known parent can start a fresh
  response at its next explicit step. A limit reached at a contiguous
  record boundary can hand off an active response intact.
- A valid record from another session cannot change the known owner's
  report, waits, session ID, or retry diagnosis. Before discovery, scoped
  diagnostics are provisional. They can be promoted by a matching opening
  event. A contiguous startup-only diagnostic log can still explain process
  failure, without supplying a resume ID. Process-level notices without a
  session remain eligible after a gap.
- CLI tail diagnosis uses the reducer's JSONL diagnostics. The supplemental
  scan retains plain-text notices and intact multiline explicit error
  envelopes attributable to a known parent or the process. It uses the
  same validator for those envelopes. Clipped tails cannot certify a
  multiline envelope.

The worker retains original response records for the adapter to reparse.
That replay uses the same framing and reducer rules and gives the adapter
its normal result-schema selection. The bounded verifier also probes for
an intact standalone object when the snapshot could be a legacy envelope.
These reads share validation with JSONL. The tail's delimiter scan only
finds candidate multiline records for validation.

## Completion

A response is current after an attributable `step_finish` with reason
`stop` and the same message identity. A wholly sessionless event stream
also needs a matching stop. A `step_start` without a session cannot
establish the parent for an explicit step. In a stream with a known
parent, response content and completion require that parent's ID. Standalone non-event
legacy result objects remain supported, including pretty-printed objects.

The reducer assembles `part.text` across part IDs, including text on the
matching finish. It tests the assembled content for malformed JSON-shaped
text and top-level error objects before exposing text or structured output.
A nested historical error in an auxiliary object is ordinary content.
Non-string `part.text` fails closed only for an explicit error envelope at
its root or inside array wrappers reached through arrays alone; ordinary
objects are opaque even when nested members contain historical errors, and
scalars, null, non-error arrays/objects and absent text retain preexisting
behavior without certifying completion. Traversal is iterative and linear,
and diagnostics never copy nested historical metadata. Explicit error flags
and conflicting envelope channels retain their fail-closed precedence. A
matching completion can clear a retry-only diagnostic after new response
content.

Prose extraction classifies each non-JSON brace opener locally and linearly.
After `{` and optional whitespace, a JSON delimiter (`"` or `}`) selects a
strict object candidate, and a nested opener (`{` or `[`) is malformed and
fails closed. An unquoted key-colon wrapper is `{`, optional whitespace, one
or more key characters (non-whitespace characters other than `{}[]",:`,
optional whitespace), then `:`; it fails closed whether it is closed,
unclosed or contains a report/array wrapper so nested content is never
promoted. Any other non-JSON `{` is a standalone literal opening brace in
ordinary prose: only that character is skipped, so a later top-level report
is still found. No brace span is rescanned or recursively nested.

Response records carrying fragments are charged by original bytes. Identity
history has a separate byte budget. Rejected and superseded identities stay
blocked until a parent step boundary. Successful completion releases its
message identity for reuse. A verified result sealed before a read limit
survives handoff and remains current across an unread range until an observed
transition invalidates it. Overflow retains verifier reports with the
expected result fields. Ordinary snapshots can also expose partial-schema
reports for compatibility. CLI schema validation and EGM transcript checks
still apply before using a report.

## Direct verifier failure diagnostic

A direct verifier adapter call without a resume ID or required EGM jobs can
return an explicit `fail` with a null session ID at EOF. The complete input
must fit the 16 MiB adapter byte limit and consist of blank lines and valid
`text` records. The records must be sessionless and carry their response
content only in `part.text`. Message IDs must resolve to a string identity
or be absent under the reducer's identity rules. A scoped record, malformed
record, other event kind or competing payload channel disqualifies the input.

The adapter checks the reducer's current assembled message after reading the
whole input. Superseded messages stay superseded. The last verifier-shaped
object must say `fail` and pass the runner's verifier schema validation.
Malformed assembled text and explicit error envelopes disqualify the
diagnostic. The adapter exposes this failure through its existing return
tuple for direct callers. It leaves the reducer unsealed and supplies no
session to resume. Worker output, verifier file snapshots and CLI completion
require the normal completion evidence for event streams.

## Counterexamples covered by the Python laws

| Input or boundary | Required observation |
| --- | --- |
| Matching stop carries a truncated `is_error` object | No result, even with structured output. The parent quota is available. |
| A nested historical error occupies one fragment of an auxiliary object | Every partition yields the same verdict. |
| Non-string `part.text` carries historical error metadata in a non-error object or array | The report survives all paths with no diagnostic or quota; only explicit root or array-wrapped error envelopes fail closed without copying historical metadata. |
| A single error object exceeds the nesting limit or contains invalid UTF-8 | The CLI cannot diagnose a quota from the broken record. |
| A worker deadline skips a prefix and the tail starts a scoped session | No parent ID or scoped retry can be recovered. |
| The verifier cannot identify a parent across a gap, and a child `is_error` record is in the diagnostic tail | No child quota classification or retry duration. |
| A record-limit handoff occurs immediately before or after a matching stop | The verified report survives a contiguous handoff. |
| A gap follows a complete parent response, then a reset is observed | The earlier report is stale. |
| A superseded fragment follows a newer sealed result | The snapshot follows the reducer's invalidation decision. |
| The last session-key duplicate changes ownership | Bounded child attribution uses the winning value. |
| Sessionless response fragments end at EOF or the stop names another message | The stream has no completed result. The same fragments followed by a matching stop can complete. |
| Direct verifier reads sessionless text fragments with no stop | A schema-valid `fail` can provide a diagnostic across partitions. A `pass` supplies no result, including with missing message IDs or late superseded text. |
| Literal prose `{` precedes a report vs. an unquoted `{ draft : <report` wrapper | The literal prose brace is skipped and the report is found under every fragment partition; unquoted key-colon wrappers fail closed whether closed, unclosed or array-wrapped. |

## Model and verification scope

`model/Stream.lean` uses Lean 4 and Std. Its abstract state has a parent,
a discovery flag, active and sealed message identities, a seen-key list and
a diagnostic class. The proofs cover parent stability, irreversible discovery
closure, foreign-input isolation, preservation of sealed results and
diagnostics at a gap, loss of partial messages at a gap, matching clean
completion and suppression of superseded identities.

The Python test runs `lean --run` on fixed traces and seeded prefixes, and
compares the projected states with those of the real Python reducer. Separate
seeded partition tests drive the adapter, worker file reader, ordinary
verifier and bounded overflow with expectations from a small independent JSON
specification. CLI fixtures exercise quota classification and resume output.

The Lean theorems apply to the abstract transition system. They do not prove
the JSON scanner, Unicode handling, byte accounting, filter for plain notices,
startup-only compatibility, direct verifier failure diagnostics, subagent
transcript checks or file and process scheduling. Those boundaries have
executable tests. An unread range may contain an unseen reset, so a preserved
result attests only to the observed records. A valid oversized foreign record
whose identity exceeds the bounded capture can invalidate the snapshot
conservatively.

From `runner/`:

```sh
PYTHONPATH=src python3 -B -m unittest discover -s test -p test_stream_laws.py
lean --run model/Stream.lean 's 1;f 1 2;t 1 2;g' 'g;s 2;r 2'
```

Trace commands are `s` (start), `f` (fragment), `t` (clean stop), `e`
(malformed stop), `r` (retry), `i` (invalidate), and `g` (gap). Each output
line contains the parent, active key, sealed key, diagnostic class,
discovery-closed flag and framing-blocked flag. Zero denotes absence for
the IDs. The Lean comparison is skipped only when no executable is available.
