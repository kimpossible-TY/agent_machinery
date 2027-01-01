# `math-agent-linter` Calibration & Benchmark Harness

This directory contains the ground-truth corpus manifest, deterministic synthetic perturbation mutators, and calibration runner used for **Phase 2 calibration** (`SPEC.md` Section 7).

## Files

- [`manifest.json`](./manifest.json) — Ground-truth manifest referencing the real PDE corpus under `Partial_Differential_Equations` (overridable via `PDE_REPO_ROOT`):
  - **Gold Positive** (`expected_pass: true`): `chapter 3/3.3.typ`, `chapter 3/3.4.typ`, `chapter 3/3.5.typ`, `chapter 3/3.6.typ`, `Supplementary/Schwartz_kernel_theorem.typ`.
  - **Hard Negative** (`expected_pass: false`): `chapter 4/4.1.typ` with 17 verified line-range defect spans (spatial deixis prose, trivial `mannot`, verbal algebra, lexical drift, fuzzy metaphor verbs, bare reference, tail collapse, and missing visual aids).
- [`synthetic_perturbations.py`](./synthetic_perturbations.py) — Four deterministic mutators (`inject_spatial_deixis`, `inject_lexical_drift`, `inject_tail_collapse`, `inject_fake_dilemma`) for Goodhart and sensitivity testing on Gold Positive excerpts.
- [`runner.py`](./runner.py) — Calibration harness that executes the parser + catalog + engine + scorer pipeline and reports separation metrics, Chapter 3 false-positive rates, `4.1.typ` span recall, per-template discrimination, and synthetic perturbation sensitivity.

## Running Dry-Run Calibration (Offline / Deterministic)

Dry-run mode exercises the real Typst parser, question catalog, batching, scorer, and metric calculations using a deterministic heuristic stub instead of calling the Gemini Decisions API:

```bash
uv run python test/benchmark/runner.py --mode document-check --dry-run
```

Save the structured JSON report for inspection or diffing:

```bash
uv run python test/benchmark/runner.py \
  --mode document-check \
  --dry-run \
  --output /tmp/benchmark-dry-run.json
```

Run in `section-check` mode (evaluating each `===` subsection with prior glossary context, without multimodal rendering):

```bash
uv run python test/benchmark/runner.py --mode section-check --dry-run
```

Override the PDE repository path via environment variable or CLI flag:

```bash
PDE_REPO_ROOT=/path/to/Partial_Differential_Equations \
  uv run python test/benchmark/runner.py --dry-run
```

## Running Live Phase 2 Calibration (`gemini-decision-2`)

Live mode calls the real Gemini Decisions API (`gemini-decision-2`, `v1beta`) and requires `GEMINI_API_KEY`:

```bash
export GEMINI_API_KEY="your-api-key"

# Stage 1 text-only subsection gate calibration:
uv run python test/benchmark/runner.py \
  --mode section-check \
  --live \
  --output calibration-section-check.json

# Stage 2 full-document calibration:
uv run python test/benchmark/runner.py \
  --mode document-check \
  --live \
  --output calibration-document-check.json
```

### Target Phase 2 Calibration Criteria (`SPEC.md` Section 7)

1. **Separation**. A positive `separation_margin` means the lowest gold score exceeds the highest defective score. For `separation_passed` the threshold must also fall strictly between them. `--pass-threshold` controls these subsection score diagnostics and the Chapter 3 subsection false-positive rate. The document field `actual_pass` comes from the conjunctive gate.
2. **Low Chapter 3 False-Positive Rate**: Minimize false alarms across `3.3.typ`–`3.6.typ`.
3. **High Recall on `4.1.typ` Labeled Defects**: Match predicted `DefectItem` spans against all 17 verified spans by overlapping `line_start..line_end` and matching `template_id`.
4. **Per-Template Discrimination Table**: Inspect `gold_mean_quality - negative_mean_quality` per template to identify weak (`delta < 0.05`) or noisy (`gold_defect_rate > 0.25`) templates and refine their `instructions` / `criteria` in `src/math_agent_linter/catalog.py`.
5. **Synthetic Goodhart Resistance**: Verify `inject_fake_dilemma` triggers `S_fake_dilemma`, while `inject_spatial_deixis`, `inject_lexical_drift`, and `inject_tail_collapse` trigger their respective target templates.

## Running Benchmark Unit Tests

The bundled fixtures exercise both scoring modes, the command line, all four perturbations and all 17 labels offline. Set `PDE_REPO_ROOT` to run the additional comparisons against the original chapters. The three-way split test also uses the separate Typst linter candidate sources. Pytest reports unavailable corpora as skips. A partial corpus still fails on missing inputs.

```bash
uv run pytest test/test_benchmark.py test/test_conjunctive_gate_and_split.py -v -rs
```
