# `math-runner` (v0.1.0)

Standalone pure-Python (`/opt/homebrew/bin/python3 -B` stdlib) + SQLite WAL deterministic state machine for 4-stage mathematical Typst gating, authoring, and two-tier context-isolated repair (`ARCHITECT_REWRITE` + `SCOPED_FIX_LOOP`) over an In-Memory Span-Splicing ACI.

Installed on `PATH` at `~/.local/bin/math-runner` → `/Users/taeyoung/Developer/agent_machinery/math-runner/bin/math-runner`.

Unlike `omb-runner`, `math-runner` is purpose-built for mathematical Typst notes:
- Zero `task-planner` `plan.json` boilerplate, zero git worktree overhead, zero software-engineering personas, zero resident daemon.
- Orchestrates all three math verification engines directly:
  1. **Engine 1 — `typst-linter` (`typst-lint check-authoring`)**: deterministic Typst AST syntax/parse check and authoring-structure rules (`authoring.no-list-in-proof`, `authoring.no-scaffolding-label`, `authoring.clean-block-title`, `authoring.require-block-title`) — **fails fast with 0 Gemini API calls** on any syntax or authoring violation.
  2. **Engine 2 — `math-agent-linter` (`section-check` & `document-check --theme both`)**: Tier-1 mathematical reliability, exposition structure, reference grounding, and multimodal light/dark rendered PDF legibility.
  3. **Engine 3 — `math-agent-linter` (`reader-check`)**: Lightweight Sequential Reader Pass over `#paragraph_tab` sub-proof paragraphs inside `#proof[...]` blocks (opening state-gap + transfer roadmap, purpose-before-operation, and repeated-tool role contrast; cleanly records `skipped_no_proof_paragraphs` when a target scope has 0 proof paragraphs).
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
  - `model-selector` / readiness mode: `--live-selector`, `--profile <id>`, or default catalog+readiness fallback order (`codex-sol` → `agy-neon-high` → `opencode-neon-high` → `agy-hydrogen-high` → `opencode-deepseek`), updating `.state/readiness.local.json` on `quota_429` / `auth_error` and falling back across `quota_group`s before pausing at `PAUSED_QUOTA` (exit `10`).

### 3. Lifecycle Management

```sh
math-runner status [--run-id <ID>] [--history] [--json]
math-runner list [--active] [--state <STATE>] [--json]
math-runner approve --run-id <ID> [--note <text>] [--run-now] [--json]
math-runner resume (--run-id <ID> | --due) [--cli codex|agy|opencode] [--model <id>] [--profile <id>] [--readiness <path>] [--live-selector] [--json]
math-runner cancel --run-id <ID> [--reason <text>] [--json]
```

---

## Exit Codes

| Exit Code | Meaning |
| :--- | :--- |
| `0` | `DONE`, passing `gate` (or `gate --dry-run`), or successful query / `approve` (without `--run-now`) / `cancel` |
| `10` | `PAUSED_QUOTA` (`pause_reason="quota_exhausted"`, `resume_after` epoch seconds set) |
| `11` | `PAUSED_APPROVAL` (`awaiting_authorization`, `dry_run_ready`, `needs_input`, or `resource_conflict`) |
| `1` | `BLOCKED` / `FAILED` on `run`, or failed hard gate on `gate` |
| `2` | Input / CLI usage / missing file / DB / environment error |

---

## State & Environment Variables

- `MATH_RUNNER_STATE_DIR` (or `--state-dir`): override state directory (default: `/Users/taeyoung/Developer/agent_machinery/math-runner/state`)
- `MATH_RUNNER_DB` (or `--db`): override SQLite DB path (default: `$STATE_DIR/math_runner.sqlite3`)
- `MATH_RUNNER_CODEX_BIN`, `MATH_RUNNER_AGY_BIN`, `MATH_RUNNER_OPENCODE_BIN`: override CLI binary paths (useful for isolated tests)
- `MATH_RUNNER_TYPST_LINT_BIN`, `MATH_RUNNER_MATH_LINTER_BIN`: override linter executable paths

---

## Running Tests

```sh
cd /Volumes/devSSD/Developer/agent_machinery/math-runner
PYTHONPATH=src /opt/homebrew/bin/python3 -B -m unittest discover -s test -v
```
