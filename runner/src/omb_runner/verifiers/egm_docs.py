"""EGM documentation verification strategy (`egm-docs`)."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path, PurePosixPath
import re
import sys

from ..config import RunnerConfig
from .. import store

def _pkg():
    return sys.modules[__package__]

EGM_PRESETS: dict[str, list[str]] = {
    "light": ["comprehension", "codebase-details"],
    "feature_spec": ["zoom-out", "comprehension", "design", "structural", "style"],
    "implementation": ["comprehension", "implementation-readiness", "codebase-details", "style"],
    "full": [
        "zoom-out",
        "comprehension",
        "design",
        "structural",
        "style",
        "implementation-readiness",
        "codebase-details",
    ],
}

EGM_LENS_MAP: dict[str, tuple[str, str | None]] = {
    "zoom-out": ("agents/zoom_out.md", "resources/document_standards/zoom-out-standard.md"),
    "comprehension": ("agents/comprehension.md", None),
    "design": ("agents/design_critic.md", "resources/document_standards/feature-spec-standard.md"),
    "structural": ("agents/structural.md", "resources/document_standards/feature-spec-standard.md"),
    "style": ("agents/style.md", None),
    "implementation-readiness": (
        "agents/implementation_readiness.md",
        "resources/document_standards/implementation-readiness-standard.md",
    ),
    "codebase-details": (
        "agents/codebase_details.md",
        "resources/document_standards/implementation-readiness-standard.md",
    ),
}

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")

def _resolve_repo_relative_file(repo: Path, rel: str) -> Path | None:
    p = PurePosixPath(rel)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        return None
    full = (repo / p)
    if not full.is_file():
        return None
    try:
        resolved = full.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(repo.resolve()):
        return None
    return resolved

def _discover_egm_context(repo: Path, target_paths: list[Path], explicit_ctx: list[str], task_read_paths: list[str]) -> list[Path]:
    seen: dict[str, Path] = {}
    target_set = {p.resolve() for p in target_paths}
    repo_resolved = repo.resolve()

    for rel in [*explicit_ctx, *task_read_paths]:
        resolved = _pkg()._resolve_repo_relative_file(repo, rel)
        if resolved and resolved not in target_set:
            seen[str(resolved)] = resolved

    for tpath in target_paths:
        text = tpath.read_text(encoding="utf-8", errors="replace")
        for match in MD_LINK_RE.findall(text):
            link = match.strip().split()[0]
            if not link or link.startswith("#") or "://" in link or link.startswith("mailto:"):
                continue
            link_no_frag = link.split("#", 1)[0]
            if not link_no_frag:
                continue
            candidate = tpath.parent / link_no_frag
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if resolved.is_file() and resolved.is_relative_to(repo_resolved) and resolved not in target_set:
                seen[str(resolved)] = resolved
    return [seen[k] for k in sorted(seen)]

def _run_egm_docs(
    conn,
    config: RunnerConfig,
    run: dict,
    ctx: dict,
    spec: dict,
    *,
    pick_candidate_fn,
    next_attempt_fn,
    now_fn,
) -> tuple[list[store.AttemptRecord], str, str | None]:
    run_id = run["run_id"]
    role = spec["role"]
    repo = Path(run["repo_root"])
    run_dir = config.state_dir / "runs" / run_id
    egm_report_dir = run_dir / "reports" / "egm"
    egm_report_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    comp_report_path = egm_report_dir / "comprehension_report.md"
    final_report_path = egm_report_dir / "goldfish_review_report.md"

    egm_root = Path(config.egm_plugin_root)
    if not (egm_root / "agents").is_dir() or not (egm_root / "resources" / "document_standards").is_dir():
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": ["EGM plugin directory missing"],
            "checked_sha": run["current_sha"],
            "evidence": [],
            "unverified_items": ["egm_plugin_missing"],
            "next_action": "verify OMB_EGM_PLUGIN_ROOT",
        }
        ctx["verification_results"] = results
        return [], "done", None

    target_paths: list[Path] = []
    for rel in spec["target_files"]:
        resolved = _pkg()._resolve_repo_relative_file(repo, rel)
        if resolved is None:
            results = dict(ctx.get("verification_results") or {})
            results[role] = {
                "role": role,
                "verdict": "unverified",
                "findings": [f"invalid or missing EGM target file: {rel}"],
                "checked_sha": run["current_sha"],
                "evidence": [],
                "unverified_items": [f"egm_target_missing:{rel}"],
                "next_action": "fix target_files path",
            }
            ctx["verification_results"] = results
            return [], "done", None
        target_paths.append(resolved)

    lenses = spec.get("lenses") or EGM_PRESETS[spec.get("preset", "light")]
    goldfish_ctx_paths = _pkg()._discover_egm_context(
        repo,
        target_paths,
        spec.get("goldfish_context", []),
        ctx["task_snapshot"].get("read_paths", []),
    )

    substeps = dict(ctx.get("verifier_substeps") or {})
    sub = dict(substeps.get(role) or {"lenses": {}, "lens_retries": {}, "not_run": []})
    lenses_done = dict(sub.get("lenses") or {})
    lens_retries = dict(sub.get("lens_retries") or {})
    not_run = list(sub.get("not_run") or [])

    uncompleted = [l for l in lenses if l not in lenses_done and l not in not_run]
    attempt_records: list[_pkg().store.AttemptRecord] = []
    lens_profiles = spec.get("lens_profiles", {})

    if uncompleted:
        candidates = {}
        for lens in uncompleted:
            profile = lens_profiles.get(lens, spec.get("profile"))
            if profile not in candidates:
                candidates[profile] = pick_candidate_fn(ctx, {**spec, "profile": profile})
            if candidates[profile] is None:
                return attempt_records, "no_candidate", None

        jobs = []
        target_list_str = "\n".join(f"- {p}" for p in target_paths)
        ctx_list_str = "\n".join(f"- {p}" for p in goldfish_ctx_paths) or "- (none)"

        for lens in uncompleted:
            persona_rel, std_rel = EGM_LENS_MAP[lens]
            persona_text = (egm_root / persona_rel).read_text(encoding="utf-8", errors="replace")
            if lens == "comprehension":
                # Strict isolation: NO document standard, NO goldfish_context, NO task.goal!
                prompt = "\n\n".join([
                    f"Mode: REVIEW\nTargetFiles (checked_sha={run['current_sha']}):\n{target_list_str}",
                    persona_text,
                    "IMPORTANT: Do NOT assume unstated context or read unrelated files. "
                    "Put your full Paraphrase ('What this proposes' and 'How the existing system works, per this document') "
                    "into evidence[0]. Report any Blocker/Major/Nit findings in findings[]. Set verdict='fail' if any Blocker or Major exists, else 'pass'.",
                    f"Output ONLY a raw JSON object matching: {_pkg()._verifier_schema_hint()}",
                ])
            else:
                std_text = (egm_root / std_rel).read_text(encoding="utf-8", errors="replace") if std_rel else "(No extra standard)"
                prompt = "\n\n".join([
                    f"Mode: REVIEW\nTargetFiles (checked_sha={run['current_sha']}):\n{target_list_str}\nGoldfishContext (bounded in-repo reading list):\n{ctx_list_str}",
                    persona_text,
                    f"Target Standard:\n{std_text}",
                    "IMPORTANT: Strict read-only. Do NOT modify any file. Prefix each finding with [Blocker], [Major], or [Nit] and include exact file/line references. Set verdict='fail' if any Blocker or Major exists, else 'pass'.",
                    f"Output ONLY a raw JSON object matching: {_pkg()._verifier_schema_hint()}",
                ])
            att = next_attempt_fn(conn, run_id, f"verify:{role}:egm:{lens}")
            cand = candidates[lens_profiles.get(lens, spec.get("profile"))]
            jobs.append((lens, att, cand, prompt))

        max_workers = max(1, min(config.max_parallel_verifiers, len(jobs)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                (lens, att, cand, pool.submit(_pkg()._run_fresh_verifier_cli, config, run, f"verify:{role}:egm:{lens}", cand, pr, att, now_fn))
                for lens, att, cand, pr in jobs
            ]
            raw_outcomes = [(lens, att, cand, fut.result()) for lens, att, cand, fut in futs]

        needs_retry = False
        for lens, att, cand, (st, fn, res) in raw_outcomes:
            attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:egm:{lens}", att, cand, st, fn, res))
            if res.status == "ok":
                lenses_done[lens] = res.structured_output
                if lens == "comprehension":
                    para = "\n".join(res.structured_output.get("evidence") or [])
                    finds = "\n".join(f"- {x}" for x in res.structured_output.get("findings") or []) or "- (none)"
                    comp_report_path.write_text(
                        f"# Comprehension Report\n\n**Target SHA:** `{run['current_sha']}`\n\n## Paraphrase & Evidence\n{para}\n\n## Findings\n{finds}\n",
                        encoding="utf-8",
                    )
            elif res.status in ("quota_429", "auth_error"):
                _pkg()._record_quota_or_auth(config, run_id, ctx, cand, res, fn)
                needs_retry = True
            else:
                retries_used = int(lens_retries.get(lens, 0))
                if retries_used < 1:
                    lens_retries[lens] = retries_used + 1
                    needs_retry = True
                else:
                    if lens not in not_run:
                        not_run.append(lens)

        sub["lenses"] = lenses_done
        sub["lens_retries"] = lens_retries
        sub["not_run"] = not_run
        substeps[role] = sub
        ctx["verifier_substeps"] = substeps

        if needs_retry:
            return attempt_records, "retry", None

    # All lenses either completed or marked not_run
    status_rows = "\n".join(
        f"| `{l}` | {'not run' if l in not_run else 'completed'} |"
        for l in lenses
    )

    if not_run:
        raw_findings = [f"[{l}] {f}" for l in lenses if l in lenses_done for f in lenses_done[l].get("findings", [])]
        findings_md = "\n".join(f"- {x}" for x in raw_findings) or "- (none)"
        final_report_path.write_text(
            f"# Goldfish Review Report\n\n**Target:** `{', '.join(spec['target_files'])}` (`{run['current_sha']}`)\n\n"
            f"## Reviewer Status\n\n| Reviewer | Status |\n| --- | --- |\n{status_rows}\n\n"
            f"## Prioritized Findings\n{findings_md}\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": raw_findings or ["one or more EGM lenses marked not run"],
            "checked_sha": run["current_sha"],
            "evidence": [str(final_report_path), *([str(comp_report_path)] if comp_report_path.is_file() else [])],
            "unverified_items": [f"egm:{l}:not_run" for l in not_run],
            "next_action": "re-run failed EGM lenses",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    # Synthesize all completed lenses
    cand = pick_candidate_fn(ctx, {**spec, "profile": lens_profiles.get("synth", spec.get("profile"))})
    if cand is None:
        return attempt_records, "no_candidate", None

    synth_persona = (egm_root / "agents" / "synthesizer.md").read_text(encoding="utf-8", errors="replace")
    synth_att = next_attempt_fn(conn, run_id, f"verify:{role}:egm:synth")
    synth_prompt = "\n\n".join([
        f"Mode: REVIEW\nTargetFiles: {', '.join(spec['target_files'])} (checked_sha={run['current_sha']})",
        synth_persona,
        f"Completed Goldfish Lens Outputs:\n{json.dumps(lenses_done, ensure_ascii=False)}",
        "Deduplicate findings across lenses, preserve [Blocker]/[Major]/[Nit] severity tags, and do NOT modify any file. "
        "Set verdict='fail' if any Blocker or Major finding remains; set verdict='pass' if only Nit or 0 findings remain.",
        f"Output ONLY a raw JSON object matching: {_pkg()._verifier_schema_hint()}",
    ])
    st, fn, res = _pkg()._run_fresh_verifier_cli(config, run, f"verify:{role}:egm:synth", cand, synth_prompt, synth_att, now_fn)
    attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:egm:synth", synth_att, cand, st, fn, res))

    if res.status in ("quota_429", "auth_error"):
        _pkg()._record_quota_or_auth(config, run_id, ctx, cand, res, fn)
        return attempt_records, "retry", None

    results = dict(ctx.get("verification_results") or {})
    if res.status != "ok":
        err = res.error_detail or res.status
        final_report_path.write_text(
            f"# Goldfish Review Report\n\n**Target:** `{', '.join(spec['target_files'])}` (`{run['current_sha']}`)\n\n"
            f"## Reviewer Status\n\n| Reviewer | Status |\n| --- | --- |\n{status_rows}\n\nSynthesizer failed: {err}\n",
            encoding="utf-8",
        )
        results[role] = {
            "role": role,
            "verdict": "unverified",
            "findings": [f"EGM synthesizer failed ({err})"],
            "checked_sha": run["current_sha"],
            "evidence": [str(final_report_path)],
            "unverified_items": [f"{role}:synth"],
            "next_action": "inspect EGM synthesizer logs",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    synth_out = dict(res.structured_output)
    findings_md = "\n".join(f"- {item}" for item in synth_out.get("findings", [])) or "- (none)"
    final_report_path.write_text(
        f"# Goldfish Review Report\n\n**Target:** `{', '.join(spec['target_files'])}` (`{run['current_sha']}`)\n\n"
        f"## Reviewer Status\n\n| Reviewer | Status |\n| --- | --- |\n{status_rows}\n\n"
        f"## Prioritized Findings (Blockers -> Major -> Nits)\n\n{findings_md}\n",
        encoding="utf-8",
    )
    ev = list(synth_out.get("evidence") or [])
    for p in (final_report_path, comp_report_path):
        if p.is_file() and str(p) not in ev:
            ev.append(str(p))
    synth_out["evidence"] = ev
    synth_out["role"] = role
    results[role] = synth_out
    ctx["verification_results"] = results
    return attempt_records, "done", None
