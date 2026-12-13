# Selector policy v4

Use the existing [recommend command](INTEGRATION.md) and [routing rules](../README.md#policy-v4).
New assessments use policy `4`. The selector still sends only the goal, acceptance criteria
and required tools, with one additional choice in the same Decisions request. This increases
input size. Explicit profile selection, caching, eligibility checks, approval and all primary
confidence thresholds retain their existing behavior. A cached assignment keeps its original
identity and policy version.

## Reading a hold

First read `status` and `reason_codes`. For a fresh evaluation, `diagnostic.axes` identifies
the blocking check. `diagnostic.action` is a suggested next step. The runner includes this
information in `selector_diagnostic` while paused at selection.

| Blocking axis | Next check |
| --- | --- |
| `acceptance` | Supply an observable outcome. |
| `spec_sufficient` | Inspect the secondary classification below, or reconcile a conflicting primary probe. |
| `needs_visual` | Confirm whether completing this task requires rendering or operating a UI. |
| `complexity`, `impact`, or both | Inspect missing distributions or review the required capability tier. |
| A named clarification probe | Use `clarification_question` for `needs_clarification`. |

`spec_gap` records the best choice and confidence independently of the primary rubric.
A specific choice needs confidence ≥ 0.80 to drive advice. When confidence is lower, the
selector adds probabilities within each group and requires group mass ≥ 0.80 to suggest a
review direction. Otherwise it says `unclear`. An old fixture can omit this answer. Invalid
supplemental distributions yield no specific advice.

| Review direction | Individual choices | Suggested review |
| --- | --- | --- |
| `implementation_context` | `sufficient`, `repository_lookup`, `implementation_discretion` | Check existing contracts and implementation choices first. |
| `product_decision` | `missing_product_requirement`, `conflicting_requirements`, `unverifiable_acceptance` | Check the expected behavior, precedence or measurable result with the owner. |
| `unclear` | `unclear` or insufficient evidence | Inspect the specification directly. |

Only a specific, confident product choice can supply `diagnostic.suggested_question`. On
an existing clarification triggered by the generic handoff probe it can refine the question.
Concrete retention and conflict probes keep their original questions. The secondary answer
never promotes a hold, authorizes a task or changes profile eligibility.

## Measuring accuracy

Run from `model-selector/`. The default preview validates all cases without reading a key,
opening assignment state or invoking a model.

```sh
PYTHONPATH=src python3 -B -m model_selector.calibration \
  --cases examples/calibration-v4.json --catalog examples/catalog.json
```

Append `--live` to send the summaries to Gemini Decisions. This can incur charges. Expect
one request per case, up to 16, with no automatic retries. The example catalog only simulates
routing. No worker runs. For offline tests, append `--responses FILE` with a JSON object
mapping each case ID to a full Decisions response including `answers.spec_gap`.
Partial results return `incomplete`, no aggregate metrics and a nonzero exit code.

Prepare labels before evaluating. Use the [example](../examples/calibration-v4.json)
format with unique case IDs, `group`, `goal`, `acceptance`, `expected_gap` and optionally
`required_tools`. IDs, groups and labels stay local. Review the summaries for sensitive text.
Track work summaries separately from controls. Collect both product and implementation cases
from a different period for the next independent evaluation.

### Live observation on 2026-12-13

Two runs used the same [12 labeled summaries](../examples/calibration-v4.json). The eight
work items were rewritten from local runner history to remove identifiers and private details.
Labels reflect the implementer's review of those summaries. Four synthetic controls exercise
missing decisions, contradictions, unmeasurable success and technical discretion. The second
run measured group suggestions after adding that aggregation. The labels and request questions
stayed fixed. Both runs had the same top choices. This is one small sample.

| Group | Best choice correct | Choice confidence ≥ 0.80 | Review direction correct on run 2 | `needs_review` |
| --- | --- | --- | --- | --- |
| Work summaries | 7/8 | 0/8 | 8/8 | 8/8 |
| Controls | 4/4 | 3/4 | 4/4 | 0/4 |

The upload task was labeled `sufficient` and predicted `repository_lookup`. Every real
summary belongs to the implementation group, so a constant prediction of that group
would also score 8/8. The three product controls received `needs_clarification`.
Question refinement for the generic handoff probe was added after these measurements
and tested offline. [The second run](validation-v4.json) records case IDs, predictions,
primary outcomes and token counts, without raw prompts or provider payloads. Each run
reported 11,120 input tokens and zero output tokens.

`accuracy` includes low-confidence predictions. `confident_accuracy` uses only specific
predictions that reach 0.80 and is null when the denominator is zero.
`suggested_review_accuracy` uses only suggestions with a direction. Always check its
denominator and the hold count. These measurements concern diagnostic labels. They
cannot establish worker quality, a reduction in holds, or production routing accuracy.
