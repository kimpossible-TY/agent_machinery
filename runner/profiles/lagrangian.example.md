# Lagrangian Profile Example & Staged Invariant Rollout

This document accompanies [`lagrangian.example.json`](./lagrangian.example.json) and illustrates how a real multi-component repository configures `omb-runner` repo invariants, open-findings tracking, OpenSpec task evidence audits, and staged `warn` -> `block` rollout.

## Review findings ledger

The push invariant reads the tracked `.omb/open-findings.json`. A missing file produces a diagnostic. Set the top-level `missing_ledger` profile option to `"pass"`, `"warn"` (default, recorded in warnings), or `"block"` (rule failure). Rule enforcement determines whether a failure blocks the push. An explicitly requested historical ledger must exist.

Initialize it with `{"findings":[]}` when the reviewer has no open assertions. Each finding has a stable ID, repo-relative tracked text path, Python multiline regular expression and one built-in command, `require-match` or `forbid-match`. See [`../schemas/open-findings.schema.json`](../schemas/open-findings.schema.json).

A resolved entry requires its full fix commit in the pushed history. Its check continues to run. Entries in the merge base cannot disappear or change their assertions. Deleting the entire ledger also fails the check if the merge base contains entries. The missing-file policy applies when there were no entries to retain. For historical replay, `omb-runner check findings --ledger /absolute/reviewer-export.json` (or `check-findings.py --ledger ...`) reads the supplied snapshot and still checks the checkout's `HEAD` blobs.

## Checked OpenSpec tasks

The default audit (`omb-runner check task-evidence`) examines newly checked tasks in changed `openspec/changes/<id>/**/tasks.md` files against the gate's diff base (standalone default `origin/main`, override with `--base REF`). Previously checked numbered tasks retain their identity when edited or moved within the file. Use `--all` for the complete backlog. Put the following comment at the end of each checked task line (unchecked tasks and fenced code examples are ignored):

```md
- [x] 2.3 Share transport headers. <!-- evidence: file=src/http.py test=tests/test_http.py#test_shared_headers commit=0123abc -->
```

Both paths must be existing repo-relative regular files. The test name must occur in the test file and the implementation commit must resolve to an ancestor of `HEAD`. The audit checks references; the tests themselves run in their normal gate.

## Stage-by-stage invariant rollout

Set a new invariant or companion rule's `enforcement` to `"warn"` to collect failures in the `warnings` array of `verify-push` JSON and the gating summary. Warnings alone allow verification to pass. Review the affected paths and command output, correct outstanding findings, then change that rule to `"block"`. Omitting `enforcement` preserves the default blocking behavior.

A companion rule can specify `require_all_paths` to require a changed file matching each pattern. If `require_any_paths` is also set, at least one of those patterns must match as well. The reader example in [`lagrangian.example.json`](./lagrangian.example.json) uses server/web paths as a conservative trigger for contract changes.

### Example rollout progression

[`lagrangian.example.json`](./lagrangian.example.json) represents the **stage-one** profile:

1. **Stage 1 (Initial adoption)**: Of the new rules, only `delivery_inventory` blocks immediately. Reader contracts, workflow, task evidence, findings, and companion failures produce warnings. Existing production rules keep their enforcement.
2. **Stage 2 (Backlog clearance)**: Promote workflow checks, new-task evidence, documentation companions, and findings to `"block"` in that order as each backlog clears.
3. **Stage 3 (Ledger & branch review enforcement)**: After provisioning the reviewer ledger (`.omb/open-findings.json`), set `missing_ledger` to `"block"`. Enable `require_branch_review_on_push: true` once branch review runs cover the intended pushes.
4. **Stage 4 (Remaining contract rules)**: Promote `reader_contracts` to `"block"` after resolving the remaining issues on `main` (e.g., the `http.py` poll shim, missing `mtime=0` in `state.py` gzip calls, duplicated EMA weights, and duplicated `Connection` header handling).
