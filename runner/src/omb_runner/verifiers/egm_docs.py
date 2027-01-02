"""EGM documentation verification strategy (`egm-docs`)."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path, PurePosixPath
import re
import shlex
import sys

from ..config import RunnerConfig
from .common import load_verifier_profile
from .common import _matches_revision, report_directory, review_fingerprint, retry_provider
from ..cli_runner import EGM_DEADLINE_FAIL, EGM_DEADLINE_UNVERIFIED, EGM_REPORT_READY
from ..egm_search import write_reference_report
from .. import store
from ..catalog_schema import EGM_LENSES, supports_step

def _pkg():
    return sys.modules[__package__]

EGM_PRESETS: dict[str, list[str]] = {
    "light": ["comprehension", "codebase-details"],
    "feature_spec": ["zoom-out", "comprehension", "design", "structural", "style"],
    "implementation": ["comprehension", "implementation-readiness", "codebase-details", "style"],
    "full": list(EGM_LENSES),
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
            parts = match.split(maxsplit=1)
            if not parts:
                continue
            link = parts[0]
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

def pending_egm_steps(spec, sub):
    lenses = spec.get("lenses") or EGM_PRESETS[spec.get("preset", "light")]
    settled = set(sub.get("lenses", {})) | set(sub.get("not_run", []))
    pending = [lens for lens in lenses if lens not in settled]
    return pending or ([] if sub.get("not_run") else ["synth"])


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
    egm_report_dir = report_directory(run_dir, run, spec) / "egm"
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

    lenses = spec.get("lenses") or EGM_PRESETS[spec.get("preset", "light")]
    template_names = {name for lens in lenses for name in EGM_LENS_MAP[lens] if name}
    template_names.add("agents/synthesizer.md")

    def resolve_targets():
        return [_pkg()._resolve_repo_relative_file(repo, rel) for rel in spec["target_files"]]

    def read_inputs():
        targets = resolve_targets()
        if None in targets:
            return None, [], [], {}
        try:
            context = _pkg()._discover_egm_context(
                repo, targets, spec.get("goldfish_context", []), ctx["task_snapshot"].get("read_paths", []))
            files = [(str(path), _pkg().integrations.sha256_file(path)) for path in [*targets, *context]]
            tree = review_fingerprint(run, run_dir, config)
            if tree is None:
                return None, [], [], {}
            templates = {name: (egm_root / name).read_text(encoding="utf-8", errors="replace")
                         for name in template_names}
            identity = [run["current_sha"], spec, files, tree, templates]
            return _pkg().integrations.canonical_digest(identity), targets, context, templates
        except (OSError, UnicodeError):
            return None, [], [], {}

    def invalid_inputs(records):
        ctx.setdefault("verification_results", {})[role] = {
            "role": role, "verdict": "unverified", "checked_sha": run["current_sha"],
            "findings": ["EGM input changed, missing or unreadable"],
            "evidence": [], "unverified_items": list(spec["target_files"]),
            "next_action": "check target files and re-run EGM review",
        }
        return records, "done", None

    lens_profiles = spec.get("lens_profiles", {})

    def lens_candidate(lens):
        return pick_candidate_fn(ctx, {**spec, "substep": lens, "profile": lens_profiles.get(lens, spec.get("profile"))})

    substeps = dict(ctx.get("verifier_substeps") or {})
    sub = dict(substeps.get(role) or {})
    scheduled_steps = set(pending_egm_steps(spec, sub))
    sub["lenses"] = {name: report for name, report in (sub.get("lenses") or {}).items()
                     if _matches_revision(report, run, ctx)}
    substeps[role] = sub
    ctx["verifier_substeps"] = substeps
    def needs_selection_refresh():
        reopened = set(pending_egm_steps(spec, sub)) - scheduled_steps
        return "selection" in spec and bool(reopened - lens_profiles.keys())

    if needs_selection_refresh():
        return [], "retry", None
    if None in resolve_targets() or any(not (egm_root / name).is_file() for name in template_names):
        return invalid_inputs([])
    # Changed inputs reopen all lenses, even if the old synthesis route is cooling.
    if any(step != "synth" and lens_candidate(step) is None for step in pending_egm_steps(spec, sub)):
        return [], "no_candidate", None

    digest, target_paths, goldfish_ctx_paths, templates = read_inputs()
    if digest is None:
        return invalid_inputs([])
    if sub.get("input_digest") != digest:
        sub = {"input_digest": digest}
        comp_report_path.unlink(missing_ok=True)
        (egm_report_dir / "document_references.json").unlink(missing_ok=True)
    lenses_done = sub.setdefault("lenses", {})
    substeps[role] = sub
    if needs_selection_refresh():
        return [], "retry", None
    lens_retries = dict(sub.get("lens_retries") or {})
    not_run = list(sub.get("not_run") or [])
    partial_lenses = {name: report for name, report in (sub.get("partial_lenses") or {}).items()
                      if report.get("checked_sha") == run["current_sha"]}
    deadline_failure = None

    uncompleted = [lens for lens in pending_egm_steps(spec, sub) if lens != "synth"]
    attempt_records: list[_pkg().store.AttemptRecord] = []
    if uncompleted:
        candidates = {lens: lens_candidate(lens) for lens in uncompleted}
        if (candidates.get("codebase-details") and not supports_step(
                candidates["codebase-details"], "codebase-details", spec.get("codebase_required_jobs"))):
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "unverified", "checked_sha": run["current_sha"],
                "findings": ["Required codebase jobs need an eligible OpenCode verifier."],
                "evidence": [], "unverified_items": list(spec["codebase_required_jobs"]),
                "next_action": "Check the OpenCode profile, tier and readiness.",
            }
            return [], "done", None
        if any(cand is None for cand in candidates.values()):
            return attempt_records, "no_candidate", None

        jobs = []
        target_list_str = "\n".join(f"- {p}" for p in target_paths)
        ctx_list_str = "\n".join(f"- {p}" for p in goldfish_ctx_paths) or "- (none)"

        for lens in uncompleted:
            cand = candidates[lens]
            persona_rel, std_rel = EGM_LENS_MAP[lens]
            persona_text = templates[persona_rel]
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
                std_text = templates[std_rel] if std_rel else "(No extra standard)"
                required_jobs = spec.get("codebase_required_jobs", []) if lens == "codebase-details" else []
                job_instructions = []
                if lens == "codebase-details" and spec.get("codebase_search", True):
                    references_path = egm_report_dir / "document_references.json"
                    live_egm = ctx.get("live_egm") is True and not ctx.get("dry_run") and not ctx.get("merge_candidate")
                    try:
                        aliases, prefetch = write_reference_report(
                            repo, run["current_sha"],
                            [p.relative_to(repo.resolve()).as_posix() for p in target_paths], references_path,
                            **({"live_config": config, "live_cache": sub.setdefault("egm_decision", {})}
                               if live_egm else {}),
                        )
                    except (OSError, ValueError) as exc:
                        print(f"EGM document references unavailable: {exc}", file=sys.stderr)
                    else:
                        alias_list = "\n".join(f"- {prefix}/ → {target}/" for prefix, target in aliases)
                        alias_hint = f"Common document path prefixes at this SHA:\n{alias_list}\n" if aliases else ""
                        search_command = shlex.join([
                            config.python_bin, str(config.runner_root / "bin" / "omb-runner"),
                            "egm-search", "--repo", str(repo), "--revision", run["current_sha"],
                        ])
                        candidate_rows = []
                        hits = prefetch["candidates"]
                        review = prefetch.get("semantic", {})
                        order = [(hit, "") for hit in hits]
                        if review.get("status") == "evaluated":
                            order = [(hits[item["candidate_index"]], f"[{item['alignment']}] ")
                                     for item in review["review_order"]]
                            job_instructions.append(
                                "The order and labels below are advisory only. Check every claim independently "
                                "against source and tests, including supported claims and unsampled requirements. "
                                "Never cite a semantic label as evidence."
                            )
                        for hit, label in order:
                            req = hit["requirement"]
                            locations = [
                                f"{kind}: {row['path']}:{row['matches'][0]['line']}"
                                for kind in ("implementation", "tests") for row in hit[kind]
                            ]
                            candidate_rows.append(
                                f"- {label}{req['document']}:{req['line']} ({', '.join(hit['terms'])})"
                                f" → {'; '.join(locations) or 'no literal match; inspect separately'}"
                            )
                        candidate_hint = (
                            "Automatically matched identifiers at the checked SHA:\n" + "\n".join(candidate_rows) + "\n"
                            if candidate_rows else ""
                        )
                        job_instructions.append(
                            alias_hint +
                            f"Resolved document references at the checked SHA: {references_path}\n"
                            "This JSON maps each quoted path to its document line and tracked repository candidates. "
                            "It also contains prefetched implementation and test excerpts. Start with these candidates "
                            "where relevant and inspect missing coverage separately.\n" +
                            candidate_hint +
                            "To look up implementation and tests together for a requirement, run:\n"
                            f"{search_command} --document PATH --line NUMBER --term 'literal'\n"
                            "Use multiple --term arguments for symbols or literals and optional --path-prefix "
                            "arguments for repository-relative directories. Verify the candidate lines in context "
                            "before drawing a conclusion. An empty result does not prove absence."
                        )
                if required_jobs:
                    job_instructions.append(
                        f"Use these exact subagent descriptions for the required checks: {json.dumps(required_jobs)}. "
                        "Launch each once and incorporate its result before giving the final verdict."
                    )
                if lens == "codebase-details" and cand["executor"] == "opencode":
                    job_instructions.append(
                        "Subagent handoff: give each delegated check a narrow, non-overlapping scope and ask it to "
                        "return promptly once it has a substantiated finding or has checked the requested paths. "
                        "Ask for a compact result with the document claim, implementation/test paths and line numbers, "
                        "and any unchecked scope. Incorporate completion notifications as they arrive. "
                        "Do not send follow-up messages to poll or hurry a running subagent. Continue independent "
                        "checks while it works. Once all required checks have returned and the evidence supports "
                        "a fail verdict, emit the final JSON with all substantiated findings. List still-pending "
                        "optional scope in unverified_items."
                    )
                prompt = "\n\n".join([
                    f"Mode: REVIEW\nTargetFiles (checked_sha={run['current_sha']}):\n{target_list_str}\nGoldfishContext (bounded in-repo reading list):\n{ctx_list_str}",
                    *job_instructions,
                    persona_text,
                    f"Target Standard:\n{std_text}",
                    "IMPORTANT: Strict read-only. Do NOT modify any file. Prefix each finding with [Blocker], [Major], or [Nit] and include exact file/line references. Set verdict='fail' if any Blocker or Major exists, else 'pass'.",
                    f"Output ONLY a raw JSON object matching: {_pkg()._verifier_schema_hint()}",
                ])
            att = next_attempt_fn(conn, run_id, f"verify:{role}:egm:{lens}")
            jobs.append((lens, att, cand, prompt))

        extended_review = False
        if "codebase-details" in uncompleted:
            repo_profile = load_verifier_profile(config, repo, ctx) or {}
            paths = repo_profile.get("egm_30min_review_paths", [])
            extended_review = any(_pkg().repo_profile.match_posix_glob(path, paths) for path in spec["target_files"])

        max_workers = max(1, min(config.max_parallel_verifiers, len(jobs)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                (lens, att, cand, pool.submit(
                    _pkg()._run_fresh_verifier_cli, config, run, f"verify:{role}:egm:{lens}", cand, pr, att, now_fn,
                    **({"extended_egm_review": True} if lens == "codebase-details" and extended_review else {}),
                    **({"egm_required_jobs": tuple(spec.get("codebase_required_jobs", []))}
                       if lens == "codebase-details" and cand["executor"] == "opencode" else {}),
                ))
                for lens, att, cand, pr in jobs
            ]
            raw_outcomes = [(lens, att, cand, fut.result()) for lens, att, cand, fut in futs]

        needs_retry = False
        for lens, att, cand, (st, fn, res) in raw_outcomes:
            attempt_records.append(_pkg()._make_attempt_record(f"verify:{role}:egm:{lens}", att, cand, st, fn, res))
            if ((res.status == "ok" or res.error_detail in (EGM_DEADLINE_FAIL, EGM_REPORT_READY))
                    and not _matches_revision(res.structured_output, run, ctx)):
                not_run.append(lens)
            elif res.error_detail in (EGM_DEADLINE_FAIL, EGM_REPORT_READY):
                deadline_failure = {
                    **res.structured_output,
                    "evidence": [*res.structured_output["evidence"], res.stdout_log_path, res.stderr_log_path],
                }
                lenses_done[lens] = deadline_failure
            elif res.error_detail in (EGM_DEADLINE_UNVERIFIED, "egm_required_jobs_unverified"):
                not_run.append(lens)
                if res.structured_output and res.structured_output.get("checked_sha") == run["current_sha"]:
                    partial_lenses[lens] = res.structured_output
            elif res.status == "ok":
                lenses_done[lens] = res.structured_output
                if lens == "comprehension":
                    para = "\n".join(res.structured_output.get("evidence") or [])
                    finds = "\n".join(f"- {x}" for x in res.structured_output.get("findings") or []) or "- (none)"
                    comp_report_path.write_text(
                        f"# Comprehension Report\n\n**Target SHA:** `{run['current_sha']}`\n\n## Paraphrase & Evidence\n{para}\n\n## Findings\n{finds}\n",
                        encoding="utf-8",
                    )
            elif retry_provider(config, run_id, ctx, role, cand, res, fn):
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
        if partial_lenses:
            sub["partial_lenses"] = partial_lenses
        substeps[role] = sub
        ctx["verifier_substeps"] = substeps

        if needs_retry and deadline_failure is None:
            return attempt_records, "retry", None

    if read_inputs()[0] != digest:
        return invalid_inputs(attempt_records)

    unfinished = [lens for lens in lenses if lens not in lenses_done]
    incomplete = {
        lens: lenses_done[lens] for lens in lenses if lens in lenses_done
        and lenses_done[lens].get("verdict") in ("unverified", "blocked")
    }
    gaps = [item for lens, output in incomplete.items()
            for item in (output.get("unverified_items") or [f"egm:{lens}:{output['verdict']}"])]
    status_rows = []
    for lens in lenses:
        if lens in incomplete:
            status = incomplete[lens]["verdict"]
        elif lens in lenses_done:
            status = "completed"
        elif lens in not_run and lens not in partial_lenses:
            status = "not run"
        else:
            status = "incomplete"
        status_rows.append(f"| `{lens}` | {status} |")
    status_rows = "\n".join(status_rows)

    if not_run or incomplete or deadline_failure is not None:
        raw_findings = [f"[{l}] {f}" for l in lenses if l in lenses_done for f in lenses_done[l].get("findings", [])]
        raw_findings.extend(
            f"[{l}, provisional] {finding}"
            for l in lenses if l in partial_lenses for finding in partial_lenses[l]["findings"]
        )
        findings_md = "\n".join(f"- {x}" for x in raw_findings) or "- (none)"
        if gaps:
            findings_md += "\n\n## Unverified Items\n" + "\n".join(f"- {item}" for item in gaps)
        final_report_path.write_text(
            f"# Goldfish Review Report\n\n**Target:** `{', '.join(spec['target_files'])}` (`{run['current_sha']}`)\n\n"
            f"## Reviewer Status\n\n| Reviewer | Status |\n| --- | --- |\n{status_rows}\n\n"
            f"## Prioritized Findings\n{findings_md}\n",
            encoding="utf-8",
        )
        results = dict(ctx.get("verification_results") or {})
        results[role] = {
            "role": role,
            "verdict": "fail" if deadline_failure else "unverified",
            "findings": raw_findings or ["one or more EGM lenses incomplete"],
            "checked_sha": run["current_sha"],
            "evidence": [
                str(final_report_path), *([str(comp_report_path)] if comp_report_path.is_file() else []),
                *((deadline_failure or {}).get("evidence") or []),
                *(ev for output in incomplete.values() for ev in (output.get("evidence") or [])),
            ],
            "unverified_items": [
                *(f"egm:{l}:not_run" for l in unfinished),
                *gaps,
                *((deadline_failure or {}).get("unverified_items") or []),
            ],
            "next_action": deadline_failure["next_action"] if deadline_failure else "re-run failed EGM lenses",
        }
        ctx["verification_results"] = results
        return attempt_records, "done", None

    # Persist completed work and refresh live routes before synthesis.
    if attempt_records and ("selection" in spec or ctx.get("readiness_path") or ctx.get("catalog_path")):
        return attempt_records, "retry", None

    # Synthesize all completed lenses
    cand = lens_candidate("synth")
    if cand is None:
        return attempt_records, "no_candidate", None

    synth_persona = templates["agents/synthesizer.md"]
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

    if retry_provider(config, run_id, ctx, role, cand, res, fn):
        return attempt_records, "retry", None

    results = dict(ctx.get("verification_results") or {})
    if res.status != "ok" or not _matches_revision(res.structured_output, run, ctx):
        err = (res.error_detail or res.status) if res.status != "ok" else "checked_sha_mismatch"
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

    if read_inputs()[0] != digest:
        return invalid_inputs(attempt_records)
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
