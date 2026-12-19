# Retrospective Finder scope study — decision rules before scoring

2026-12-18. Prior work inspected: Antigravity v1/v2 including both repositories,
historical counts, examples and path formats. This is a **new comparison** on
old data, not a prospective or never-seen benchmark. No live model jobs.

* Freeze `sources.py` cutoffs. Only matched snapshot, pass/fail Synth, oldest
  completion per base/head, earlier finished ancestor on same base, >=8
  cumulative paths. PR14 uses the second parent of the merge candidate.
  Keep zero-finding steps for costs. Document gaps, including changes that
  cancel a path out of the PR. A transition may include new implementation.
* Choose on LG except `5e47b476d5`. Freeze a policy before scoring that large
  series and PR14 separately. No later retuning on either. Earlier labels in
  the same chain may inform later decisions, never current/future labels.
* Primary target: first resolved path in each BLOCKER or SHOULD_FIX in Synth,
  if in the cumulative diff. Collapse exact duplicates. Record out-of-scope,
  unresolved, and NIT. Report BLOCKER separately, all changed paths cited
  together, unique file/step, and sites with no previous report as checks.
  These are location proxies. A cited path is neither sufficient evidence
  for detection nor proof of a bug.
* Always include files changed from the previous review. For remaining files
  rank by: random order, size, directory, recency/history, unweighted hops,
  static edge strength, finite weighted walks, restart walk (PPR), heat
  kernel, graph + history, node fields and greedy pair reward (with and
  without revisit penalty), plus regularized supervised controls. Sweep
  scales and cost penalties. Use static v2 with cutoff 0.25. Seed walks
  at changed files. No optimization on test labels. Test a shuffled
  graph or seed control. Check a second cost definition.
* Primary cost: `o200k_base` tokens in cumulative per-file Git patches;
  sensitivity: patch + source. This is neither billed credits nor a record
  of actual tokens read. Primary score is area under the residual anchor
  coverage vs residual cost curve (linear interpolation within each file),
  averaged equally over base series with residual anchors. Random order
  has expected area 0.5. Use LOGO (leave one base out) predictions in
  development for learned methods. Compare one best per family. Prefer a
  simple fixed rule within 0.02 of best (order: single simple feature,
  one-hop/hops, walk, history/field, pairwise, learned). Report group
  instability and within-development selection bias. No significance
  claims on sparse bases.
* Secondary: hard budgets at 10/25/50/75/90/100% of residual tokens,
  skip non-fitting files; include mandatory cost in total. Point out
  underfill. Check last published sites as additional mandatory scope.
  Do not propose replacing the gate with a subset if any observed
  BLOCKER is missed or primary inclusion is <95% on either test series.
  Even passing is insufficient to change production without live tests.
* Estimate distance density per token, unreachable separately, with
  within-transition comparisons and attempt a finite decay length only if
  supported. Measure consecutive previous opportunities on unchanged
  content, including cited evidence vs mere assignment. Contrast repeated
  identical snapshots where possible. Confounding and censoring apply.
