"""Pure zero-I/O reasoning-effort tiering policy for math-runner repair and authoring states."""
from __future__ import annotations

from typing import Any

MECHANICAL_STAGES = frozenset({"typst-lint", "typst-compile"})
MECHANICAL_ENGINES = frozenset({"typst-lint", "typst-compile"})
MECHANICAL_TEMPLATE_PREFIXES: tuple[str, ...] = ("typst.", "authoring.")


def _extract_target_engines(target: dict[str, Any]) -> list[str]:
    engines: list[str] = []
    raw_list = target.get("engines")
    if isinstance(raw_list, (list, tuple, set)):
        for item in raw_list:
            if isinstance(item, str) and item.strip():
                val = item.strip().lower()
                if val not in engines:
                    engines.append(val)
    raw_single = target.get("engine")
    if isinstance(raw_single, str) and raw_single.strip():
        val = raw_single.strip().lower()
        if val not in engines:
            engines.append(val)
    return engines


def _extract_target_template_ids(target: dict[str, Any]) -> list[str]:
    tids: list[str] = []
    raw_list = target.get("template_ids")
    if isinstance(raw_list, (list, tuple, set)):
        for item in raw_list:
            if isinstance(item, str) and item.strip():
                val = item.strip()
                if val not in tids:
                    tids.append(val)
    raw_single = target.get("template_id")
    if isinstance(raw_single, str) and raw_single.strip():
        val = raw_single.strip()
        if val not in tids:
            tids.append(val)
    return tids


def _is_mechanical_template_id(template_id: str) -> bool:
    return template_id.startswith(MECHANICAL_TEMPLATE_PREFIXES)


def _target_has_non_mechanical_signal(target: Any) -> bool:
    if not isinstance(target, dict):
        return True
    tids = _extract_target_template_ids(target)
    if tids:
        return any(not _is_mechanical_template_id(tid) for tid in tids)
    engines = _extract_target_engines(target)
    if engines:
        return any(eng not in MECHANICAL_ENGINES for eng in engines)
    return False


def _target_is_mechanical(target: Any) -> bool:
    if not isinstance(target, dict):
        return False
    tids = _extract_target_template_ids(target)
    if tids:
        return all(_is_mechanical_template_id(tid) for tid in tids)
    engines = _extract_target_engines(target)
    if engines:
        return all(eng in MECHANICAL_ENGINES for eng in engines)
    return False


def is_mechanical_repair(
    *,
    failed_stage: str | None = None,
    repair_targets: list[dict[str, Any]] | None = None,
) -> bool:
    """Return True iff the repair consists solely of mechanical Typst syntax/authoring/compile fixes.

    A repair is classified as mechanical when:
    - `failed_stage` is in `MECHANICAL_STAGES` (`"typst-lint"`, `"typst-compile"`) and no target
      carries an explicit non-mechanical semantic defect; OR
    - `repair_targets` is non-empty and every target uses only mechanical engines
      (`"typst-lint"`, `"typst-compile"`) or `typst.*` / `authoring.*` template IDs.
    """
    stage_norm = failed_stage.strip().lower() if isinstance(failed_stage, str) and failed_stage.strip() else None
    if stage_norm in MECHANICAL_STAGES:
        if repair_targets and any(_target_has_non_mechanical_signal(rt) for rt in repair_targets):
            return False
        return True

    if not repair_targets:
        return False
    return all(_target_is_mechanical(rt) for rt in repair_targets)


def resolve_effective_effort(
    *,
    state_name: str,
    failed_stage: str | None = None,
    repair_targets: list[dict[str, Any]] | None = None,
    candidate_effort: str | None = None,
    explicit_effort: str | None = None,
    executor: str | None = None,
) -> str:
    """Resolve the effective reasoning effort for a math-runner execution step.

    Policy:
    1. Explicit non-empty, non-`"default"` caller `--effort` override is honored unconditionally.
    2. `opencode` executor or `"model-defined"` candidate effort preserves `candidate_effort or "default"`.
    3. `ARCHITECT_REWRITE` and `AUTHORING` keep `candidate_effort or "high"`.
    4. `SCOPED_FIX_LOOP` uses `"low"` for purely mechanical repairs (`typst-lint`/`typst-compile`/
       `typst.*`/`authoring.*`) and `"medium"` for localized semantic/reader/document repairs.
    5. Fallback returns `candidate_effort or "high"`.
    """
    exp = explicit_effort.strip() if isinstance(explicit_effort, str) else ""
    if exp and exp != "default":
        return exp

    exec_norm = executor.strip().lower() if isinstance(executor, str) else ""
    cand_eff = candidate_effort.strip() if isinstance(candidate_effort, str) and candidate_effort.strip() else None
    if exec_norm == "opencode" or cand_eff == "model-defined":
        return cand_eff or "default"

    if state_name in ("ARCHITECT_REWRITE", "AUTHORING"):
        return cand_eff or "high"

    if state_name == "SCOPED_FIX_LOOP":
        if is_mechanical_repair(failed_stage=failed_stage, repair_targets=repair_targets):
            return "low"
        return "medium"

    return cand_eff or "high"


__all__ = [
    "MECHANICAL_ENGINES",
    "MECHANICAL_STAGES",
    "MECHANICAL_TEMPLATE_PREFIXES",
    "is_mechanical_repair",
    "resolve_effective_effort",
]
