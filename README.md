# agent_machinery

A Python standard-library-first monorepo for deterministic coding-agent orchestration, model routing & readiness tracking, fail-closed verification gating, Typst math authoring pipelines, and revmux contract tooling.

## Architecture & How Components Fit Together

```text
                       ┌──────────────────────┐
                       │    model-selector    │  catalog, task routing,
                       │  (readiness/quota)   │  per-group quota cooldowns
                       └──────────▲───────────┘
                                  │
 ┌─────────────────────┐   select │ feedback   ┌──────────────────────┐
 │   Local Coding CLIs │◀─────────┴───────────▶│   runner (omb-runner)│
 │ codex / agy /       │  execute & verify     │  SQLite WAL state    │
 │ opencode / cursor   │                       │  machine & push gate │
 └─────────────────────┘                       └──────────┬───────────┘
                                                          │ GATING
                                                          ▼
                                               ┌──────────────────────┐
                                               │ common-tools         │
                                               │ (omb-common)         │
                                               │ repo-status,         │
                                               │ verify-files,        │
                                               │ test-log, acceptance │
                                               └──────────────────────┘

 ┌──────────────────────┐                      ┌──────────────────────┐
 │     math-runner      │─────────────────────▶│ linters/             │
 │ Typst authoring FSM  │  4-stage hard gate   │ math-agent-linter    │
 └──────────────────────┘                      └──────────────────────┘

 ┌──────────────────────┐                      ┌──────────────────────┐
 │ revmux-manual-runner │─────────────────────▶│  revmux-results-mcp  │
 │ staged contract run  │  staged envelopes    │  MCP server          │
 └──────────────────────┘                      └──────────────────────┘
```

- **`runner/` (`omb-runner`)** is the core deterministic execution and verification state machine. It runs local coding CLIs (`codex`, `agy`, `opencode`, `cursor`) against a plan or branch diff, isolates work, and enforces fail-closed `VERIFYING` + `GATING` checks before marking a run `DONE`.
- **`model-selector/`** provides task-based model selection, capability/policy catalogs, and runtime readiness/quota cooldown tracking (`.state/readiness.local.json`) shared by `runner` and `math-runner`.
- **`common-tools/` (`omb-common`)** supplies bounded, read-only verification primitives (`repo-status`, `verify-files`, `test-log`, `acceptance-check`, `pm-packet`) invoked during `omb-runner` gating.
- **`math-runner/`** is a deterministic Typst mathematical authoring and scoped repair state machine built on the same SQLite WAL + `model-selector` readiness pattern.
- **`linters/math-agent-linter/`** is the Typst math document parser, lexicon/style scorer, and 4-stage hard gate used by `math-runner`.
- **`revmux-manual-runner/`** executes manual revmux contract runs and produces schema-validated staged envelopes.
- **`revmux-results-mcp/`** exposes an MCP server for inspecting approved snapshots and staged revmux results.

## Components

| Directory | Package / CLI | Purpose |
| --- | --- | --- |
| [`runner/`](./runner/README.md) | `omb-runner` | Deterministic coding-agent execution & verification state machine (Python 3.11+ stdlib + SQLite WAL) |
| [Harness data](./runner/HARNESS_DATA.md) | `harness-data` | Local events, outcome labels and [historical snapshots with quality checks](./runner/HARNESS_HISTORY.md) for OMB and Math Runner |
| [`model-selector/`](./model-selector/README.md) | `model_selector` | Policy-driven model routing, readiness state, and quota-group fallback |
| [`common-tools/`](./common-tools/README.md) | `omb-common` | Shared read-only gating utilities (`repo-status`, `verify-files`, `test-log`, `acceptance-check`) |
| [`math-runner/`](./math-runner/README.md) | `math-runner` | Deterministic Typst math authoring, 4-stage gating, and scoped repair loop |
| [`linters/math-agent-linter/`](./linters/math-agent-linter/SPEC.md) | `math_agent_linter` | Typst math authoring, structural, and document linter |
| [`revmux-manual-runner/`](./revmux-manual-runner/README.md) | `revmux-manual-runner` | Manual revmux contract runner and envelope producer |
| [`revmux-results-mcp/`](./revmux-results-mcp/README.md) | `revmux-results-mcp` | MCP server for reading approved snapshots and staged revmux results |

## Decision support

[Selector v4](model-selector/docs/POLICY_V4.md) explains review holds and measures diagnostic accuracy on labeled task summaries. [Acceptance coverage and EGM search](runner/SEMANTIC_REVIEWS.md) compare independent requirements with checklists and prioritize document claims against pinned code and tests. Both review commands have offline previews. External classification requires explicit opt-in and cannot authorize execution or satisfy a gate.

## Quick Start (`omb-runner`)

Requirements: **Python 3.11+**, **git**, and at least one supported local coding CLI (`codex`, `agy`, `opencode`, or `cursor`).

### 1. Install `omb-runner`

```sh
# Editable install (registers the `omb-runner` console script)
pip install -e ./runner

# Or run directly / symlink
ln -sf "$(pwd)/runner/bin/omb-runner" ~/.local/bin/omb-runner
```

### 2. Check Your Environment (`doctor`)

Verify installed CLIs, companion tools (`omb-common`, `model-selector`), and model readiness:

```sh
omb-runner doctor
```

### 3. Onboard a Repository (`init`)

Detect the default branch, test stack, and architecture docs, and generate `.omb-runner.json` plus a managed `pre-push` hook:

```sh
# Preview generated files without writing
omb-runner init --repo /path/to/your-repo --dry-run

# Initialize in minimal (warn-only) or strict (blocking) mode
omb-runner init --repo /path/to/your-repo --preset minimal
```

### 4. Run a Read-Only Branch Review

```sh
omb-runner review --repo /path/to/your-repo --base origin/main \
  --verify-deep-code --verify-code-test
```

See [`runner/README.md`](./runner/README.md) for the full state machine reference, `start` workflow, and environment variables.

## Running Tests

GitHub Actions runs the Runner test suite on every pull request, regardless of which files changed. Merging into `main` requires the `unittest (ubuntu-latest)` check to pass.

```sh
# runner
PYTHONPATH=runner/src python3 -B -m unittest discover -s runner/test -v

# common-tools
python3 -B -m unittest discover -s common-tools/tests -v

# model-selector
PYTHONPATH=model-selector/src python3 -B -m unittest discover -s model-selector/test -v
PYTHONPATH=model-selector/src python3 -B -m unittest discover -s model-selector/tests -v
```

## External Worktree (`linters/typst-linter`)

`linters/typst-linter/` is managed in a separate repository (`typst-packages`, `feat/typst-lint` branch) and excluded via `.gitignore`. To attach it locally:

```sh
git -C /path/to/typst-packages worktree add ./linters/typst-linter feat/typst-lint
```

## License

This project is licensed under the [MIT License](./LICENSE).
