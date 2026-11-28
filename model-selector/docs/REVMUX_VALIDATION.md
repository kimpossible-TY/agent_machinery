# Revmux adapter validation — 2026-11-13 (KST)

Implementation target: `/Users/taeyoung/Developer/model-selector`.
No existing project files need replacement: the adapter, tests, fixtures and these
documents are additive. Existing Planner/recommend modules and production candidate
catalog are unchanged.

## Executed evidence

- 49 unittest methods passed: 30 existing regressions plus 19 adapter tests.
- The actual Revmux v0.2.7 binary supplied by the installer parsed a generated
  profile in a separate temporary config. Exact resolved finder names, lenses,
  executors/models/efforts, synthesis and whole-stage verify matched the preview.
  Limits resolved to read-only sandbox, max parallel2, verify groups1. Neither
  sentinel codex nor claude executable was invoked.
- Synthetic complex correctness and reuse/design finders selected Sol xhigh;
  synthesis selected Sol high, whole-stage verify Sol xhigh. Generic routing on
  the same fixture still chose high, demonstrating the review floor correction.
  This was tested for balanced, quality and economy preferences.
- With low-complexity synthetic tasks, docs/comments and synthesis selected Terra
  high, whereas architecture and verify retained Sol high. Roles/lenses also
  appeared in the existing Decision request-body allowlist through the task goal.
- Unsupported executor/model/effort, unobserved registry, unknown availability,
  blocked quota and unsupported exact effort do not fabricate a model. Uncertain
  or unclear decisions, missing decisions/criteria and upstream timeout block
  profile generation. A synthetic elapsed deadline discards late assignments.
- Changed review revision rejects an old fixture bundle. Stable inputs preserve
  task identity, and changing revision/lenses/requested effort changes it.
- CLI exit0 preview, exit2 blocked against the real inactive catalog, and exit1
  invalid numeric timeout were exercised. Bodies/rosters/stages and mandatory
  simulation/nonexecution labels were checked.

## Not executed / not established

No real Google or Codex inference, key-file read, source/credential external
transmission, product review, bot call, install configuration/SOUL change, push
or PR. The optional parser subcommand is not an inference test. Operator-set
tiers/effort floors have no measured review-quality or cost calibration yet.
The adapter is intentionally offline-only; it does not enable dynamic production
routing or weaken the installer's verified static read-only profile.
