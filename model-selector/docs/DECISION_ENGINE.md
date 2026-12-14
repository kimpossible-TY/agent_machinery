# Local decision engine

Automatic recommendations use the two-axis engine by default. The model, request allowlist,
one-call limit and explicit `--live` requirement are unchanged. The CLI keeps policy v4
for the rubric and identifies the local adapter separately as `selector-ordinal-1`.
The engine uses the Python standard library. It has no network, model, database or executor client.

## Inspect a fixture

Run from `model-selector` with an unused fixture database.

```sh
export PYTHONPATH=src
mkdir -p .state
dir=$(mktemp -d .state/decision-demo.XXXXXX)
python3 -B -m model_selector.cli recommend --task examples/task.json \
  --catalog examples/catalog.json --decision-file examples/decision.json \
  --state "$dir/assignments.sqlite3"
python3 -B -m model_selector.cli review-queue --fixtures --limit 10 \
  --state "$dir/assignments.sqlite3"
python3 -B -m model_selector.cli review-queue --fixtures --order down_kl \
  --state "$dir/assignments.sqlite3"
```

Without `--fixtures` the queue accepts only stored Gemini assignments from the current
adapter. Keep separate state files for live and fixture work. The queue opens an existing
SQLite database read-only, reports counts and emits local task IDs with numeric review
signals. Treat IDs as private. It never sends requests, reassigns tasks, records a
review as complete or grants execution. There is no schema migration or background job.

## Context floors

After the original specification, concentration, confidence, eligibility and GUI gates,
`floors.assess` applies `selector-context-3` to the goal and acceptance criteria.
Authentication, access control, recovery and data loss can require impact tier 3.
Durable state, including `UserDefaults`, can require impact tier 2. Related constraints on protocol effects,
version compatibility or concurrent commits can require complexity tier 3.
Documentation-only declarations at the start can exclude descriptive clauses.
Active requirements still apply. Presentation and documentation exclusions are
narrow heuristics. Check `floor_policy.reasons`
on an unexpected escalation. Wording can cause both missed and spurious matches.

These rules can only narrow the original automatic candidate list. Impact tier 3
recommends independent verification. No matching profile returns `unavailable`.
An explicitly requested profile still takes the existing eligibility path.
Resume and `check-candidates` recheck the floor. A stored automatic selection
that no longer qualifies or lacks the required impact-3 review recommendation
cannot silently continue. The original row remains intact. Supply a revised
task ID after reviewing the input if a new recommendation is needed.

## Numerical contract

`decision_engine.ordinal` receives two immutable axes. The Selector supplies
thresholds and floors. For each axis it takes the maximum of the fixed floor,
the ceiling of the declared score, the ceiling of the original weighted sum
and tier 3 when the raw grade-3 mass reaches 0.20. The larger axis wins.
The adapter checks both grades independently against v4 and the fixed floors.

For review only, normalize the mass and re-estimate the score from that law.
A mismatch between the resulting maximum and the assigned rubric tier sets
`aligned=false` and suppresses joint distances. These are distribution diagnostics.
They do not model confidence, a changed GUI answer or the cost of a real correction.

* `down_kl` is the infimum of the sum of KL(q‖p) in nats. Every binding axis must
  clear both its mean and upper-tail constraints. The projection uses exponential
  tilting and, when both constraints bind, the conditional non-tail law.
  `up_kl` takes the cheapest way for either axis to cross the global boundary.
* `down_field` and `up_field` give signed boundaries for a common tilt proportional
  to p(k) exp(hk). The susceptibility is the variance. The axis report compares
  the linear and exact tilted means at h = 0.01. A strict threshold can have
  distance zero. Unsupported moves, fixed floors and infinite fields use JSON null.
* `lower_mass` multiplies the two probabilities of falling below the assigned
  minimum tier under a working independence assumption. `mass_min` and `mass_max`
  are Fréchet bounds. `excess_units` sums lower-level probabilities. A fixed floor
  rules out mass beneath it. These scores are uncalibrated review signals.

The default queue sorts descending by `lower_mass`. `--order down_kl` sorts ascending
and excludes null distances. Ties use task ID. `--limit` accepts 1 through 1000.
A checksum binds the task digest, identity, source, versions, selection, fallbacks, assessment,
floor and diagnostics to detect accidental mix-ups. It provides no authentication.
Legacy, mismatched, unscored and malformed rows do not participate. Their counts
remain visible. A checksum or engine marker requires both markers and matching
versions. Relabeling an engine result as a legacy row returns `needs_review`.
Normal assignment reuse never recomputes scores or consumes a model call.

## Advisory calculations and fallback

`tier_loss` describes the rubric tier in hypothetical units. A missed mandatory hold
or under-tier decision costs 14 plus rework, an excess tier costs 1, and an unnecessary
hold costs 5. The model gives the specification gap mass 1 − sufficiency and otherwise
uses the maximum of independent ordinal draws subject to the floors. The reported risk
weights mean loss at 92% and the worst 10% of losses at 8%. It does not change a tier.

Only a score-confidence or concentration hold with a resolved GUI answer and eligible
profiles can receive `information`. It compares hypothetical rejudgment, evidence
and clarification signals after cost, including the chance of no information. A single
tail threshold covers all signals. The nominal rework cost is 3 and rejudgment accuracy
is 0.78. The suggestion requires agreement over rework costs 1, 3, 5 and accuracies
0.60, 0.78, 0.90. The costs and likelihoods in `model_selector/advice.py` are assumptions.
Even unanimous advice keeps the original hold. No extra call, question or execution follows.

Errors, tier disagreement or elapsed computation beyond 100 ms discard the numeric
result and keep the guarded tiers or original hold. The budget is a post-computation
check on bounded local work, with no asynchronous worker. Set
`MODEL_SELECTOR_DECISION_ENGINE=0` to disable numerical processing for fresh decisions.
The deterministic floors, manual eligibility, permissions, GUI, verification and
approval gates stay in force. Existing SQLite rows keep their original provenance.

The regression suite exercises mathematical boundaries, soft holds, failure handling,
source separation, resume and review order. Run `PYTHONPATH=src python3 -B -m unittest
discover -s tests -v`. Retrospective ranking is exploratory. A separate prospective
sample with adjudicated outcomes is needed to establish savings or change decision
authority. Automatic demotion, alternate providers, project pooling and DAG optimization
are outside the active routing policy.
