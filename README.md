# agent_machinery

Personal monorepo for agent orchestration, model selection, runners, MCP tools, and linters.

## Subprojects

- `common-tools/` — Shared OpenMausBots CLI utilities (`omb-common`)
- `model-selector/` — Task-based model routing, readiness tracking, and evaluation
- `runner/` — Deterministic execution & verification state machine (`omb-runner`)
- `math-runner/` — Deterministic Typst math authoring & gating state machine
- `revmux-manual-runner/` — Manual revmux contract runner
- `revmux-results-mcp/` — MCP server for revmux staged results
- `linters/math-agent-linter/` — Typst math authoring & document linter

## External Worktree (`linters/typst-linter`)

`linters/typst-linter/` is managed separately in [`kimpossible-TY/typst-packages`](https://github.com/kimpossible-TY/typst-packages) (`feat/typst-lint` branch) and excluded via `.gitignore`.

To re-attach it on a new machine:

```sh
git -C /path/to/typst-packages worktree add ./linters/typst-linter feat/typst-lint
```
