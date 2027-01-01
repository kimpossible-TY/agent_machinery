"""Shared resolution and loading of local GUI design skill documents."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

MAX_DESIGN_SKILL_CHARS = 16000
MAX_DESIGN_SKILLS_TOTAL_CHARS = 48000


def _skills_hub() -> Path:
    return Path(os.environ.get("AGENT_SKILLS_ROOT")
                or (Path.home() / "Developer" / "agent_skills")).expanduser()


def design_skill_search_roots(repo_root: Path, canonical_root: Path) -> list[Path]:
    return [
        repo_root / ".agents" / "skills",
        canonical_root / ".agents" / "skills",
        _skills_hub(),
    ]


def resolve_design_skill_candidate(
    repo_root: Path,
    canonical_root: Path,
    raw_ref: str,
) -> tuple[Path | None, str]:
    """Resolve one skill ref the same way for local verifiers and VM screening."""
    ref = str(raw_ref).strip()
    if not ref:
        return None, ref
    repo_root = Path(repo_root)
    if ref.endswith(".md"):
        p = Path(ref)
        if p.is_absolute():
            if p.is_file():
                return p.resolve(), ref
        else:
            p_rel = (repo_root / ref).resolve()
            if p_rel.is_file():
                return p_rel, ref
        return None, ref
    for root_dir in design_skill_search_roots(repo_root, Path(canonical_root)):
        p = root_dir / ref / "SKILL.md"
        if p.is_file():
            return p.resolve(), ref
    return None, ref


def resolve_design_skill_docs(
    repo_root: Path,
    canonical_root: Path,
    skill_refs: list[str],
) -> tuple[list[dict], list[str]]:
    """Resolve and read local design skill SKILL.md files with SHA-256 provenance."""
    loaded: list[dict] = []
    missing: list[str] = []
    total_chars = 0
    for raw in skill_refs:
        candidate, ref = resolve_design_skill_candidate(repo_root, canonical_root, raw)
        if not ref:
            continue
        if candidate is None:
            missing.append(ref)
            continue
        raw_bytes = candidate.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        text = raw_bytes.decode("utf-8", errors="replace")
        remaining = max(0, MAX_DESIGN_SKILLS_TOTAL_CHARS - total_chars)
        excerpt = text[: min(MAX_DESIGN_SKILL_CHARS, remaining)]
        truncated = len(excerpt) < len(text)
        total_chars += len(excerpt)
        loaded.append({
            "name": ref,
            "path": str(candidate),
            "sha256": sha,
            "excerpt": excerpt,
            "truncated": truncated,
        })
    return loaded, missing
