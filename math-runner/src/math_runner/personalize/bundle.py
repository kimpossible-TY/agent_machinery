"""Reconstructible proposals, operator judgments, and paired decisions."""
from __future__ import annotations

from difflib import unified_diff
import os
from pathlib import Path

from .. import __version__
from .._publish import open_directory
from ..study.active import model, plans
from .._storage import digest, local_file, read, read_regular, require
from . import render, scores, source, storage

PLAN = "math-personalize-plan-v1"
REVIEW = "math-personalize-review-v1"
DECISION = "math-personalize-decision-v1"
CHECKS = ("mathematics", "hypotheses", "argument", "references", "light", "dark")
RULES = {"original": "preserve_baseline", "bridge": "local_transition",
         "recall": "name_object", "cue": "trace_terms"}


def _protocol():
    here = Path(__file__).resolve().parent
    return {"version": __version__, "code": digest([(p.name, digest(read(p))) for p in
             sorted(here.glob("*.py"))]), "study": plans.protocol(), "checks": list(CHECKS),
            "rule_ids": RULES, "uncertainty": model.POLICY["uncertainty_penalty"]}


def _load(path):
    return storage.load_json(storage.state_path(path))


def _entrypoint(binding, project):
    root = Path(binding["repo"])
    main = root / "main.typ"
    book = main != Path(binding["target"]) and main.exists()
    require(project == book, "Use --project-render for a book section, omit it for standalone material")
    return digest(local_file(root, "main.typ", 4 << 20)) if book else None


def _typst_package_roots(prefix):
    candidates = []
    if prefix == "@package-cache":
        env = os.environ.get("TYPST_PACKAGE_CACHE_PATH", "").strip()
        if env:
            candidates.append(Path(env))
        xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
        if xdg:
            candidates.append(Path(xdg) / "typst" / "packages")
        candidates.append(Path.home() / "Library" / "Caches" / "typst" / "packages")
        candidates.append(Path.home() / ".cache" / "typst" / "packages")
    elif prefix == "@package-local":
        env = os.environ.get("TYPST_PACKAGE_PATH", "").strip()
        if env:
            candidates.append(Path(env))
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        if xdg:
            candidates.append(Path(xdg) / "typst" / "packages")
        candidates.append(Path.home() / "Library" / "Application Support" / "typst" / "packages")
        candidates.append(Path.home() / ".local" / "share" / "typst" / "packages")
    roots, seen = [], set()
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        if resolved not in seen and resolved.is_dir():
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _read_dependency(root, rel):
    for prefix in ("@package-cache/", "@package-local/"):
        if rel.startswith(prefix):
            inner = Path(rel[len(prefix):])
            require(
                not inner.is_absolute() and len(inner.parts) >= 4 and ".." not in inner.parts,
                f"Invalid package dependency path: {rel}",
            )
            for pkg_root in _typst_package_roots(prefix[:-1]):
                target = pkg_root / inner
                if not target.exists():
                    continue
                with open_directory(target.parent, canonical=True) as directory:
                    return read_regular(target.name, 16 << 20, dir_fd=directory)[0]
            raise ValueError(f"Missing Typst package dependency: {rel}")
    return local_file(root, rel, 16 << 20)


def _merge_compiled_deps(records, *, require_present=True):
    merged = {}
    for record in records:
        if record.get("status") != "compiled":
            continue
        deps = record.get("dependencies")
        require(
            isinstance(deps, dict)
            and "main.typ" in deps
            and all(isinstance(k, str) and isinstance(v, str) for k, v in deps.items()),
            "Missing compiled book dependency hashes",
        )
        for rel, sha in deps.items():
            prev = merged.get(rel)
            require(prev is None or prev == sha, "Book dependency changed across previews")
            merged[rel] = sha
    if require_present:
        require("main.typ" in merged, "Missing compiled book dependency hashes")
    return dict(sorted(merged.items()))


def _extract_book_dependencies(proofs, project):
    if not project:
        return None
    records = [record for pair in proofs.values() for record in pair.values()]
    return _merge_compiled_deps(records, require_present=True)


def _candidate_book_dependencies(proofs, candidate_name, project):
    if not project or not candidate_name or candidate_name not in proofs:
        return None
    return _merge_compiled_deps(proofs[candidate_name].values(), require_present=True)


def verify_book_dependencies(binding, project, expected_deps):
    entrypoint = _entrypoint(binding, project)
    if not project:
        require(expected_deps is None, "Unexpected book dependencies for standalone preview")
        return None
    require(
        isinstance(expected_deps, dict)
        and expected_deps.get("main.typ") == entrypoint
        and all(isinstance(k, str) and isinstance(v, str) for k, v in expected_deps.items()),
        "Book entry or dependency manifest changed",
    )
    root = Path(binding["repo"]).resolve()
    for rel, expected_sha in expected_deps.items():
        if expected_sha.startswith("symlink->"):
            target_rel = expected_sha[len("symlink->"):]
            require(
                target_rel in expected_deps and not expected_deps[target_rel].startswith("symlink->"),
                f"Invalid symlink dependency binding: {rel}",
            )
            rel_path = Path(rel)
            require(
                not rel_path.is_absolute() and bool(rel_path.parts) and ".." not in rel_path.parts,
                f"Invalid symlink dependency path: {rel}",
            )
            orig = root / rel_path
            try:
                resolved = orig.resolve(strict=True)
                expected_target = (root / target_rel).resolve(strict=True)
            except OSError as exc:
                raise ValueError(f"Book dependency changed: {rel}") from exc
            require(
                (orig.is_symlink() or resolved != orig)
                and resolved.is_relative_to(root)
                and resolved == expected_target,
                f"Book dependency changed: {rel}",
            )
            continue
        require(
            digest(_read_dependency(root, rel)) == expected_sha,
            f"Book dependency changed: {rel}",
        )
    return entrypoint


def _derive(config, binding, spec, observations, project):
    """Re-evaluate the native source and every declared observation, even on apply."""
    fresh, raw, scope = source.binding(binding["target"], binding["draft"], binding["repo"],
                                       binding["scope_args"])
    require(storage.json_bytes(fresh) == storage.json_bytes(binding), "Manuscript, mode, draft or scope changed")
    require(type(project) is bool, "Invalid preview type")
    if not project:
        render.require_standalone_heading(config, raw)
    syntax = Path(config.typst_lint_bin).resolve().parent
    entrypoint = _entrypoint(binding, project)
    dossier, cards = source.generate(raw, syntax, scope, spec)
    require(project or not dossier["needs_project"], "A standalone preview cannot evaluate project dependencies")
    weights, evidence = scores.transport(observations, spec["family"])
    files = {}
    rows = {}
    for name, (content, patch) in cards.items():
        diff = "".join(unified_diff(raw.decode().splitlines(True), content.decode().splitlines(True),
                                    fromfile="original.typ", tofile=name + ".typ")).encode()
        files[name + ".typ"] = content
        files[name + ".diff"] = diff
        rows[name] = {"sha256": digest(content), "diff_sha256": digest(diff), "change": patch,
                      "guidance": RULES[name]}
    body = {"format": PLAN, "protocol": _protocol(), "binding": fresh, "project_render": project,
            "entrypoint_sha256": entrypoint, "spec": spec, "site": dossier,
            "evidence": evidence, "candidates": rows}
    return body, files, weights


def _seal(body, files, proofs):
    require(set(proofs) == set(body["candidates"]), "Incomplete proof set")
    for key, row in scores.designs(files["original.typ"], body["spec"], proofs).items():
        body["candidates"][key]["design"] = row
    book_deps = _extract_book_dependencies(proofs, body["project_render"])
    return plans.seal(dict(body, book_dependencies=book_deps, renderings=proofs))


def _template(plan):
    return {"format": REVIEW, "plan": plan["fingerprint"], "checks": {
        name: {"proof": digest([card, plan["renderings"][name]]),
               "results": dict.fromkeys(CHECKS), "note": ""}
        for name, card in plan["candidates"].items()}}


def create(config, target, draft, repo, scope_args, spec, observations, project, dest):
    folder = storage.state_path(dest)
    require(not folder.exists(), "Choose a fresh proposal directory")
    binding, _, _ = source.binding(target, draft, repo, scope_args)
    body, files, _ = _derive(config, binding, spec, observations, project)
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    proofs = {}
    for name in body["candidates"]:
        proofs[name], pdfs = render.compile_pair(config, binding, files[name + ".typ"], project, folder.parent)
        for theme, content in pdfs.items():
            files[name + "-" + theme + ".pdf"] = content
    require(sum(map(len, files.values())) <= 128 << 20, "Choose a smaller section for proofing")
    book_deps = _extract_book_dependencies(proofs, project)
    require(source.binding(target, draft, repo, scope_args)[0] == binding
            and _entrypoint(binding, project) == body["entrypoint_sha256"], "Changed during proofing")
    verify_book_dependencies(binding, project, book_deps)
    plan = _seal(body, files, proofs)
    files["plan.json"] = storage.json_bytes(plan)
    files["review-template.json"] = storage.json_bytes(_template(plan))
    storage.publish(folder, files)
    return {"status": "review_required", "plan": str(folder.resolve()),
            "plan_sha256": plan["fingerprint"], "candidates": list(proofs),
            "compiled_both": [name for name, pair in proofs.items() if render.distinct(pair)],
            "omitted": plan["site"]["omitted"], "support": plan["evidence"]["support"],
            "source_edited": False, "semantic_calls": 0}


def restore(config, folder, expected):
    folder = storage.state_path(folder)
    plan = storage.load_json(folder / "plan.json")
    require(plan["fingerprint"] == expected and plan["format"] == PLAN, "Wrong proposal pin")
    body, files, w = _derive(config, plan["binding"], plan["spec"], plan["evidence"]["observations"],
                             plan["project_render"])
    proofs = plan["renderings"]
    require(storage.json_bytes(plan) == storage.json_bytes(_seal(body, files, proofs)),
            "Changed proposal, toolchain, proof or study")
    verify_book_dependencies(plan["binding"], plan["project_render"], plan.get("book_dependencies"))
    for filename, expected_data in files.items():
        require(local_file(folder, filename, storage.MAX_JSON) == expected_data, "Changed Typst source or diff")
    for name, pair in proofs.items():
        require(set(pair) == set(render.THEMES), "Missing preview")
        for theme, record in pair.items():
            if record["status"] == "compiled":
                pdf = local_file(folder, name + "-" + theme + ".pdf", render.LIMIT)
                require(pdf.startswith(b"%PDF-") and digest(pdf) == record["sha256"], "Changed preview PDF")
                metrics = render.inspect_pdf(pdf)
                require(storage.json_bytes(metrics) == storage.json_bytes(record["visual"]), "PDF content or theme no longer matches")
    return plan, files, w


def gate_reviews(plan, review):
    template = _template(plan)
    require(set(review) == set(template) and review["format"] == REVIEW
            and review["plan"] == plan["fingerprint"]
            and set(review["checks"]) == set(template["checks"]), "Wrong review or incomplete comparison")
    gates = {}
    for op, expected in template["checks"].items():
        check = review["checks"][op]
        require(set(check) == set(expected) and check["proof"] == expected["proof"]
                and set(check["results"]) == set(CHECKS)
                and all(v is None or type(v) is bool for v in check["results"].values())
                and type(check["note"]) is str and len(check["note"]) <= 1200,
                "Review must bind to both previews and use true, false, or null")
        missing = [k for k in CHECKS if check["results"][k] is None]
        failed = [k for k in CHECKS if check["results"][k] is False]
        if not check["note"].strip():
            missing.append("reason")
        if not render.distinct(plan["renderings"][op]):
            failed.append("two_distinct_compiles")
        gates[op] = {"ok": not (missing or failed), "missing": missing, "failed": failed}
    return gates


def _decision(config, folder, pin, review_path, explicit, rationale):
    plan, files, w = restore(config, folder, pin)
    review = _load(review_path)
    gates = gate_reviews(plan, review)
    evidence = plan["evidence"]
    designs = {k: v["design"] for k, v in plan["candidates"].items()}
    recommendation = scores.evaluate(w, evidence, designs, gates)
    pick = recommendation["choice"]
    reason = recommendation["reason"]
    require((explicit is None and rationale is None) or
            (explicit in gates and type(rationale) is str and 0 < len(rationale.strip()) <= 600),
            "An exact operator choice needs its reason")
    if explicit is not None:
        require(pick is not None and gates[explicit]["ok"], "A direct choice cannot waive review")
        pick = explicit
        reason = "explicit_editor_choice"
    selected = plan["candidates"].get(pick)
    new_target = plan["binding"]["base"] == source.MISSING
    status = ("manual_review" if pick is None else "author_draft" if new_target
              else "keep_original" if pick == "original" else "reviewed_edit")
    return plans.seal({
        "format": DECISION, "status": status, "why": reason, "choice": pick,
        "original_sha256": plan["binding"]["original"], "binding": plan["binding"],
        "project_render": plan["project_render"],
        "book_dependencies": plan.get("book_dependencies"),
        "selected_book_dependencies": _candidate_book_dependencies(
            plan["renderings"], pick, plan["project_render"]
        ) if pick else None,
        "reviewed_visual": {t: v["visual"] for t, v in plan["renderings"][pick].items()} if pick else None,
        "plan": folder.name, "plan_sha256": pin, "review": review_path.name, "review_sha256": digest(review),
        "editor_choice": explicit, "editor_reason": rationale, "model": recommendation,
        "gates": gates, "support": evidence["support"], "family": plan["spec"]["family"],
        "selected_sha256": selected["sha256"] if selected else None,
        "change": selected["change"] if selected else None,
        "can_run": status in ("reviewed_edit", "author_draft"), "approval_required": True,
        "source_edited": False, "live_gate_completed": False}), files


def decide(config, folder, pin, review, explicit, rationale, output):
    dest = storage.state_path(output)
    folder = storage.state_path(folder)
    review = storage.state_path(review)
    storage.pin(dest, folder)
    storage.pin(dest, review)
    result, _ = _decision(config, folder, pin, review, explicit, rationale)
    storage.publish_json(dest, result)
    return {**{k: result[k] for k in ("status", "why", "choice", "can_run", "model", "support", "gates")},
            "decision": str(dest.resolve()), "decision_sha256": result["fingerprint"],
            "source_edited": False, "semantic_calls": 0}


def replay(config, path, expected):
    path = storage.state_path(path)
    obj = _load(path)
    require(obj["format"] == DECISION and obj["fingerprint"] == expected, "Wrong decision pin")
    decision, files = _decision(config, storage.sibling(path, obj["plan"]), obj["plan_sha256"],
                                storage.sibling(path, obj["review"]), obj["editor_choice"], obj["editor_reason"])
    require(storage.json_bytes(decision) == storage.json_bytes(obj), "Decision, review or evidence changed")
    selected = files.get(str(obj["choice"]) + ".typ")
    return decision, selected


def guarded(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except (AttributeError, KeyError, TypeError, IndexError, StopIteration, RecursionError,
            OverflowError, ZeroDivisionError) as exc:
        raise ValueError("Malformed proposal, observation or review") from exc


def recheck_inputs(path, pin):
    """The target now contains the candidate. Recheck the retained evidence separately."""
    path = storage.state_path(path)
    decision = _load(path)
    require(decision.pop("fingerprint") == digest(decision) == pin, "Changed decision during verification")
    folder = storage.sibling(path, decision["plan"])
    plan = storage.load_json(folder / "plan.json")
    require(plan.pop("fingerprint") == digest(plan) == decision["plan_sha256"]
            and storage.json_bytes(plan["protocol"]) == storage.json_bytes(_protocol()), "Proposal changed during verification")
    review = _load(storage.sibling(path, decision["review"]))
    require(digest(review) == decision["review_sha256"], "Changed review during verification")
    for name, row in plan["candidates"].items():
        for ext, sha in ((".typ", row["sha256"]), (".diff", row["diff_sha256"])):
            require(digest(local_file(folder, name + ext, storage.MAX_JSON)) == sha, "Changed candidate")
        for theme, result in plan["renderings"][name].items():
            if result["status"] == "compiled":
                require(digest(local_file(folder, name + "-" + theme + ".pdf", render.LIMIT)) == result["sha256"],
                        "Changed PDF during verification")
    b = plan["binding"]
    require(_entrypoint(b, plan["project_render"]) == plan["entrypoint_sha256"], "Book entry changed")
    verify_book_dependencies(b, plan["project_render"], plan.get("book_dependencies"))
    if b["draft"]:
        require(source.snapshot(Path(b["draft"]))[0] == b["original"], "Starting draft changed")
    _, evidence = scores.transport(plan["evidence"]["observations"], plan["spec"]["family"])
    require(storage.json_bytes(evidence) == storage.json_bytes(plan["evidence"]), "Changed study evidence")
