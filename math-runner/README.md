# `math-runner` (v1.0.0)

Standalone pure-Python (`python3 -B` stdlib) + SQLite WAL deterministic state machine for 4-stage mathematical Typst gating, authoring, and two-tier context-isolated repair (`ARCHITECT_REWRITE` + `SCOPED_FIX_LOOP`) over an In-Memory Span-Splicing ACI.

Installed on `PATH` at `~/.local/bin/math-runner` → `$AGENT_MACHINERY_ROOT/math-runner/bin/math-runner`.

Stateful runs record [Harness events v1](../runner/HARNESS_DATA.md) in the Math Runner SQLite database.
From the repository root, use `runner/bin/harness-data --db math-runner/state/math_runner.sqlite3 status`
to check collection coverage. Read-only `gate` and `review` commands do not emit run events.
For runs predating instrumentation, see [historical snapshots and quality checks](../runner/HARNESS_HISTORY.md).

Unlike `omb-runner`, `math-runner` is purpose-built for mathematical Typst notes:
- Zero `task-planner` `plan.json` boilerplate, zero git worktree overhead, zero software-engineering personas, zero resident daemon.
- Orchestrates all three math verification engines directly:
  1. **Engine 1 — `typst-linter` (`typst-lint check-authoring`)**: deterministic Typst AST syntax/parse check and authoring-structure rules (`authoring.no-list-in-proof`, `authoring.no-scaffolding-label`, `authoring.clean-block-title`, `authoring.require-block-title`) — **fails fast with 0 Gemini API calls** on any syntax or authoring violation.
  2. **Engine 2 — `math-agent-linter` (`section-check` & `document-check --theme both`)**: Tier-1 mathematical reliability, exposition structure, reference grounding, and multimodal light/dark rendered PDF legibility.
  3. **Engine 3 — `math-agent-linter` (`reader-check`)**: Lightweight Sequential Reader Pass over `#paragraph_tab` sub-proof paragraphs inside `#proof[...]` blocks (opening state-gap + transfer roadmap, purpose-before-operation, and repeated-tool role contrast; cleanly records `skipped_no_proof_paragraphs` when a target scope has 0 proof paragraphs).
     The reader also checks whether the text explains why a new mathematical tool is needed. It reads the target prose and up to 2,400 preceding characters from the local lead-in. A missing explanation appears as a non-blocking `P_tool_introduction` warning. Paragraph-level results in `reader_tool_advisory` include the advisory verdict and whether the ordinary checks scored, skipped, or did not select that paragraph. A skipped paragraph has a null score. Advisory failures are reported as unavailable and do not produce repair targets.
- Runs with an authoring prompt compile the candidate after the syntax and lexicon checks, before the subsection semantic pass. Use `--check-compile` on `gate` or on a repair-only `run` for the same check. A book uses its project renderer and verifies the candidate appears in Typst's input dependencies. Standalone drafts compile directly. An in-scope compiler diagnostic supplies the file and line for a local repair. An external dependency or out-of-scope error stops the run with the compiler message. The read-only `gate --check-compile --dry-run` performs a real compile and uses offline semantic checks.
- For repeated-tool contrast, the reader judges the paragraph where the second application occurs and reads the surrounding proof. A later explanation of the reverse direction can satisfy the check; the first use does not need to anticipate it.
- **Architecture — Pure Reducer + Two-Tier Repair + In-Memory Span-Splicing ACI**:
  - **Pure State-Transition Reducer (`src/math_runner/reducer.py`)**: 100% pure, zero-I/O, deterministic functions and frozen `TransitionDecision` dataclasses (`classify_repair_tier`, `compute_allowed_aci_spans`, `reduce_gate_outcome`, `reduce_repair_outcome`) decouple control-flow and retry-budget logic from SQLite and subprocess activities.
  - **Two-Tier Repair Routing (`ARCHITECT_REWRITE` vs `SCOPED_FIX_LOOP`)**:
    - Stage 1 `typst-lint` defects always route to `SCOPED_FIX_LOOP` (`mode="patch_local"`) first so mechanical syntax/title errors are fixed fast without consuming semantic retry budget.
    - Structural compression defects (`S_exposition_density`, `B_logical_granularity`, `B_unstructured_multi_check`, `tail_collapse_warning`, quantitative compression) route to `ARCHITECT_REWRITE` (`mode="expand_structure"`, attempt `architect_rewrite:<SID>`), granting the full enclosing `#proposition`/`#theorem`+`#proof` or subsection span to expand mathematical motivation and intermediate sub-proof derivations.
    - Localized mathematical/reader defects route to `SCOPED_FIX_LOOP` (`mode="patch_local"`, attempt `scoped_fix:<SID>`) over merged macro-balanced padded block windows.
  - **In-Memory Span-Splicing ACI (`src/math_runner/aci.py`)**: invokes worker CLIs in `read_only` mode with structured JSON span patches (`schemas/span_patch_result.schema.json`), enforces `allowed_spans` bounds in memory, and runs a ~50ms Stage 1 `typst-lint` AST/authoring preflight before atomically updating `<file.typ>` (passing `preflight_feedback` on retry without touching `<file.typ>` on disk if preflight fails).

---

## Hard Invariants

1. **No skip-to-`DONE`**: `AUTHORING -> DONE`, `ARCHITECT_REWRITE -> DONE`, and `SCOPED_FIX_LOOP -> DONE` (`FORBIDDEN_SKIP_TRANSITIONS`) are forbidden at the SQLite store layer (`InvalidTransitionError`). Every run must pass a fresh `GATING` checkpoint matching the current `<file.typ>` SHA-256 (`target_sha256 == verified_gate_sha256`) to reach `DONE`.
2. **Authorization boundary**: `math-runner gate` is strictly read-only. `math-runner run` never invokes an editing CLI or modifies `<file.typ>` without `--authorize` (or subsequent `math-runner approve`); without `--authorize` or with `--dry-run`, it checkpoints SQLite and pauses at `PAUSED_APPROVAL` (exit `11`).
3. **Single-file SHA-256 repository write boundary**: In addition to structural `read_only` span-splicing in `aci.py`, pre/post SHA-256 snapshots (`workspace_guard.py`) enforce defense-in-depth that **only** `<file.typ>` may be modified during `AUTHORING`, `ARCHITECT_REWRITE`, and `SCOPED_FIX_LOOP`. Any creation, modification, or deletion outside `<file.typ>` triggers an immediate rollback and transitions the run to `BLOCKED` (exit `1`, `reason="write_boundary_violation"`).

---

## CLI Commands

### Reviewed writing and revision in v1.0

[Personalization](docs/STUDY-V100.md) compares an existing Typst section or
a new draft with three local alternatives. Pick an earlier equality and the
line that uses it. `personalize plan` writes native candidates, diffs and
light and dark PDFs under a private `validation/<name>/state/` folder.
`personalize decide` combines explicit checks with uncertainty relative to
the original. `personalize explain` puts the equations and estimates on one
page. `personalize verify` replays the decision. Observations are opt-in.

Only `run --personalized … --expect-personalized-sha256 …` can install the
selected version, after ordinary authorization. The exact file, scope and
reviewed renderings are pinned, including the same excerpt layout for
standalone material. A fresh full gate with semantic cache disabled is
mandatory; actual API calls are distinguished from cached reuse. On failure
the runner restores its own provisional edit and preserves conflicting
changes. `personalize recover` is for interrupted installations only.
See [validation](validation/2026-12-24-study-v100/README.md) for the scope
of the experiments and the local-only tests.

The study and personalization commands use the existing Typst syntax adapter.
Set `MATH_RUNNER_TYPST_LINT_BIN` to the installed `typst-lint` executable beside
`syntax_client.py`. Install Typst, Poppler, `qpdf` and `math-agent-linter` for rendering.
Run `bin/math-runner study --help` to list local study tools. Reader records,
prior surveys and generated reports stay outside version control.

### Manuscript review

Run `math-runner review --help` to preview advisory checks for proof strategy,
editing regressions, personal style, prerequisites and motivation. Use
`math-runner wiki impact --repo-root BOOK` before refreshing a changed theorem
to trace direct applications and downstream references. All review commands
default to an offline preview. Only `--live` can send passages to Gemini.
Review never starts the runner, advances a gate, edits a manuscript or applies
a theorem card. For examples and limits, see the [Korean guide](examples/review/README.md)
and [evaluation results](validation/2026-12-13-math-review/README.md).

### 1. Read-Only 4-Stage Hard Gate (`gate`)

```sh
math-runner gate <file.typ> \
  [--lines START:END | --subsection S0X | --section] [--document] \
  [--repo-root <dir>] [--replace-in-repo <relpath>] \
  [--output-pdf <path>] [--output-dark-pdf <path>] \
  [--glossary <text|path>] [--all-proof-paragraphs] \
  [--dry-run] [--json]
```

### 2. Stateful Authoring & Context-Isolated Scoped Repair (`run`)

```sh
math-runner run <file.typ> \
  [--lines START:END | --subsection S0X | --section] [--document] \
  [--prompt <text> | --prompt-file <path>] \
  [--repo-root <dir>] [--replace-in-repo <relpath>] \
  [--cli codex|agy|opencode] [--model <id>] [--effort low|medium|high|xhigh|default] \
  [--profile <id>] [--catalog <path>] [--readiness <path>] [--selector-state <path>] \
  [--decision-file <path>] [--live-selector] \
  [--run-id <ID>] [--max-retries 2] \
  [--output-pdf <path>] [--output-dark-pdf <path>] \
  [--glossary <text|path>] [--all-proof-paragraphs] \
  [--dry-run] [--authorize] [--json]
```

- **With `--prompt` / `--prompt-file`**: runs `AUTHORING -> GATING` (and `ARCHITECT_REWRITE` / `SCOPED_FIX_LOOP -> GATING` up to `--max-retries` if needed).
- **Without `--prompt` / `--prompt-file`**: starts directly at `GATING` on existing `<file.typ>` and routes repairs through `ARCHITECT_REWRITE` (`expand_structure`) or `SCOPED_FIX_LOOP` (`patch_local`) via `aci.py` if defects are found.
- **Routing**:
  - Direct local CLI mode for interactive sessions: `--cli codex|agy|opencode [--model <id>]`
  - Automatic catalog runs refresh their candidates on resume so recovered providers can rejoin. Explicit CLI and profile choices retain their own routing rules. For older Selector runs missing the original tier and fallback authorization, request a new assignment before dispatch. Readiness files must pass Model Selector validation, including owner-only file permissions.
  - The local catalog sets `require_verified_math_profiles`. A math route needs an available readiness entry with `verified_by` (`operator` or `live_probe`) and `verified_at`. A static availability flag alone cannot enable it. Use `codex-sol-62` or `codex-sol-62-deep` for Sol 6.2.
  - `model-selector` / readiness mode: `--live-selector`, `--profile <id>`, or the catalog’s `routing_preferences.math` order (Sol 6.2 → Neon → DeepSeek Eco → Ember, with verified paid fallback profiles last), updating `.state/readiness.local.json` on `quota_429` / `auth_error` and falling back across `quota_group`s before pausing at `PAUSED_QUOTA` (exit `10`).
  - Automatic routing requires a catalog with `available` local profiles declaring `repository` and `shell`. An existing readiness file must pass the shared readiness schema and file checks before dispatch. A standalone installation can rely on static availability only when its catalog does not require verified profiles. Unknown profiles, including fallbacks, are excluded. Missing or empty catalogs cannot create a default assignment. A pin requires capability tiers and limits substitutes to ordinary profiles at least as capable. The explicit `--cli` path is operator-directed and remains separate.
  - Offline `--decision-file` assignment results and simulated assignments cannot become executable Math Runner candidates. Use Model Selector directly to inspect simulations. Live candidates must match the resolved catalog, including model, effort and quota group.

### 3. Lifecycle Management

```sh
math-runner status [--run-id <ID>] [--history] [--json]
math-runner list [--active] [--state <STATE>] [--json]
math-runner approve --run-id <ID> [--note <text>] [--run-now] [--json]
math-runner resume (--run-id <ID> | --due) [--cli codex|agy|opencode] [--model <id>] [--profile <id>] [--readiness <path>] [--live-selector] [--json]
math-runner cancel --run-id <ID> [--reason <text>] [--json]
```

`list` and `status` read an existing database without installing new tables.
For archives with all write bits cleared, reads use a private temporary copy
including the WAL. Changes during copying abort the read. Closing the reader
removes the copy. Writable databases use SQLite's live read transactions.
Use `approve --run-now` for immediate execution. A plain `approve` records
authorization and leaves the run in `PAUSED_APPROVAL` with
`pause_reason=approved_pending_execution`. Use `resume --run-id <ID>` with the
approved routing, or `cancel --run-id <ID>`. Scheduled `resume --due` handles
quota pauses only. It reports skipped IDs and reasons in `skipped`. A changed
queue entry (`run_changed`) or an unavailable saved model identity
(`model_identity_changed`) does not interrupt independent jobs. For a changed
model, restore the catalog before retrying the queue or explicitly select a
new route with `resume --run-id <ID>` where permitted.
If the manuscript changes while waiting, cancel the stale
run and start a new one so its scope matches the current version. A changed
target detected during quota recovery is parked with `pause_reason=target_changed`
and leaves the due queue.

---

## Exit Codes

| Exit Code | Meaning |
| :--- | :--- |
| `0` | `DONE`, passing `gate` (or `gate --dry-run`), or successful query / `approve` (without `--run-now`) / `cancel` |
| `10` | `PAUSED_QUOTA` (`pause_reason="quota_exhausted"`, `resume_after` epoch seconds set) |
| `11` | `PAUSED_APPROVAL` (`awaiting_authorization`, `dry_run_ready`, `needs_input`, or `resource_conflict`) |
| `1` | `BLOCKED` / `FAILED` on `run`, failed hard gate on `gate`, or `recovery_conflict` on `personalize recover` / `run` |
| `2` | Input / CLI usage / missing file / DB / environment error, or `study` result with `status="incomplete"` |

---

## State & Environment Variables

- `MATH_RUNNER_STATE_DIR` (or `--state-dir`): override state directory (default: `$AGENT_MACHINERY_ROOT/math-runner/state`)
- `MATH_RUNNER_DB` (or `--db`): override SQLite DB path (default: `$STATE_DIR/math_runner.sqlite3`)
- `MATH_RUNNER_CODEX_BIN`, `MATH_RUNNER_AGY_BIN`, `MATH_RUNNER_OPENCODE_BIN`: override CLI binary paths (useful for isolated tests)
- `MATH_RUNNER_TYPST_LINT_BIN`, `MATH_RUNNER_MATH_LINTER_BIN`: override linter executable paths

---

## Running Tests

```sh
cd "$AGENT_MACHINERY_ROOT/math-runner"
PYTHONPATH=src python3 -B -m unittest discover -s test -v
```

The default suite checks both Codex command lines offline. The optional non-Git directory
probe starts the local CLI and expects it to reject a missing output schema. Run it only
in an isolated environment with network access disabled. Set
`MATH_RUNNER_TEST_CODEX_PROBE=1` and run just
`test_routing_and_codex_fixes.RoutingAndCodexFixesTests.test_opt_in_codex_reaches_missing_schema_in_non_git_directory`
with `PYTHONPATH=src:test python3 -B -m unittest -v`.

## Refresh theorem cards from Typst

Books with `rules/math-wiki.json` can refresh existing cards after editing a
labeled theorem, lemma, or other supported statement. Run these as separate commands.

```sh
math-runner wiki status --repo-root /path/to/book
math-runner wiki propose --repo-root /path/to/book
math-runner wiki apply PROPOSAL_ID --repo-root /path/to/book
```

`status` reports changed statements and unresolved source anchors. `propose`
extracts the new statement at each existing label, asks a read-only Codex agent
to update its assumptions and conclusion, validates the candidate against Typst,
and asks a fresh agent session to review its mathematical fidelity. It prints a
diff and stores the reviewed proposal in the runner state directory. Add
`--model` or `--effort` to override the existing Codex defaults. A current wiki
returns `up_to_date` without an agent call.

`apply` takes the reviewed proposal ID. It checks the proposal and verifies the
current hashes of the wiki and its source files before atomically replacing the
wiki. Use the same `--state-dir` for both commands if you override it. A stale
proposal or failed review requires a fresh proposal. A removed or ambiguous
source label requires a human decision about the affected card. Statement
changes drive refreshes. Proof-only changes and new labels can be handled by
editing the corresponding cards directly.
