"""Independent GUI acceptance for a trusted merge plan only."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from . import gui_backends, integrations, repo_profile, store, verifiers
from .verifiers.gui import DEFAULT_GUI_OWNER, capture_digest

GUI_STRATEGIES = {"gui-external", "gui-background", "gui-live"}
PUBLISHER_GUI_STRATEGIES = GUI_STRATEGIES | {"gui-design"}
MAX_GUI_METADATA_BYTES = 1024
MAX_GUI_RESULTS_BYTES = gui_backends.MAX_GUI_RESULTS_BYTES
_MAX_GUI_RESULTS_BYTES = MAX_GUI_RESULTS_BYTES


def _read_evidence(path, limit):
    def open_regular(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=open_regular) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("invalid GUI evidence file size or type")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("GUI evidence exceeded size limit")
        return data


def policy_commit(config, repo, base):
    """Bootstrap a missing base policy only from a trusted, exact-base registration."""
    root = config.state_dir.resolve() / "merge-policies"
    pin = root / (base + ".json")
    if not pin.exists():
        return base
    if pin.resolve() != pin or root.is_relative_to(repo):
        raise ValueError("untrusted_merge_registration")
    reg = json.loads(repo_profile._read_regular_file_nofollow(pin))
    if not isinstance(reg, dict) or reg.get("repository") != str(repo_profile.resolve_canonical_repo_root(repo)):
        raise ValueError("merge_registration_repo_mismatch")
    commit = reg.get("policy_commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("invalid_registered_policy_commit")
    existing = subprocess.run(["git", "-C", repo, "ls-tree", base, "--", ".omb-runner.json",
                               ".omb-runner-merge.json"], capture_output=True, env=repo_profile.clean_git_env())
    if existing.returncode or existing.stdout:
        raise ValueError("merge_registration_cannot_override_base")
    return commit


def _runner_report(conn, config, canonical_root, identity, spec, folder, plan):
    """Read a separately executed background review selected by the trusted build operator."""
    source = _read_evidence(folder / "source-run-id", MAX_GUI_METADATA_BYTES).decode("utf-8").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", source):
        raise ValueError("invalid_gui_source")
    run = store.load_run(conn, source)
    ctx = run["context"]
    sha = identity["candidate_sha"]
    gate = ctx.get("gate_summary") or {}
    status = gate.get("checks", {}).get("repo_status") or {}
    role = "gui-background"
    vr = ctx.get("verification_results", {}).get(role) or {}
    receipt = vr.get("gui_receipt") or {}
    if (run["state"] != "DONE" or run["current_sha"] != sha or not ctx.get("review_only")
            or ctx.get("merge_candidate") or ctx.get("dry_run") or ctx.get("review_base_sha") != identity["base_sha"]
            or ctx.get("canonical_repo_root") != canonical_root
            or gate.get("passed") is not True or status.get("dirty") is not False or status.get("head") != sha
            or vr.get("verdict") != "pass" or vr.get("checked_sha") != sha or vr.get("unverified_items")
            or receipt.get("target_surface") != plan["target_surface"] or receipt.get("artifact_id") != plan["artifact_id"]
            or not any(v["role"] == role and v.get("strategy") == role and v.get("required", True)
                       for v in ctx.get("verification_specs", []))):
        raise ValueError("unverified_gui_run")
    attempts = [a for a in store.list_step_attempts(conn, source) if a["step_name"] == "verify:" + role]
    if not attempts:
        raise ValueError("missing_gui_attempt")
    a = attempts[-1]
    if (a["attempt"] != receipt.get("attempt") or a["status"] != "ok" or a["exit_code"] != 0
            or a["profile_id"] != spec["runner_gui_profile"] or not a["finished_at"]):
        raise ValueError("unverified_gui_attempt")
    root = config.state_dir.resolve() / "runs" / source
    role_token = gui_backends.gui_role_token(role)
    trace = root / "logs" / f"gui-{role_token}-attempt-{a['attempt']}.audit.jsonl"
    report = root / "reports" / f"gui-{role_token}-acceptance-results.json"
    if report.resolve() != report or trace.resolve() != trace:
        raise ValueError("gui_record_changed")
    try:
        data = _read_evidence(report, MAX_GUI_RESULTS_BYTES)
    except (OSError, ValueError) as exc:
        raise ValueError(f"gui_results_unreadable: {exc}") from exc
    trace_bytes = _read_evidence(trace, MAX_GUI_RESULTS_BYTES)
    if (not trace_bytes
            or hashlib.sha256(trace_bytes).hexdigest() != receipt.get("trace_sha256")
            or not gui_backends.trace_supports_receipt(
                (json.loads(line) for line in trace_bytes.splitlines() if line.strip()),
                vr.get("gui_backend"), plan["cases"])
            or hashlib.sha256(data).hexdigest() != receipt.get("results_sha256")):
        raise ValueError("gui_record_changed")
    artifacts = root / "reports" / "gui-artifacts" / role_token
    if (artifacts.resolve() != artifacts or not receipt.get("captures_sha256")
            or capture_digest(json.loads(data)["cases"], artifacts) != receipt["captures_sha256"]):
        raise ValueError("gui_capture_changed")
    return data, report


def check(conn, config, repo, identity, profile, specs, *, trusted_state_dir=None, deliver_repo_root=None,
          publisher=False):
    checks = {}
    strategies = PUBLISHER_GUI_STRATEGIES
    for spec in specs:
        if not spec.get("required", True) or spec.get("strategy") not in strategies:
            continue
        role = spec["role"]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                checks[role] = _verify(conn, config, repo, identity, profile, spec, Path(tmp),
                                       trusted_state_dir=trusted_state_dir, deliver_repo_root=deliver_repo_root)
        except FileNotFoundError:
            checks[role] = {"reason": "missing_gui_evidence_or_verifier"}
        except (OSError, ValueError, store.RunNotFoundError, subprocess.SubprocessError):
            checks[role] = {"reason": "unverifiable_gui_evidence"}
    return checks


def _verify(conn, config, repo, identity, profile, spec, tmp, *, trusted_state_dir=None, deliver_repo_root=None):
    role = spec["role"]
    sha = identity["candidate_sha"]
    gui = profile.get("gui_test") or {}
    design = spec["strategy"] == "gui-design"
    path = spec.get("acceptance_plan_path") or gui.get("acceptance_plan_path")
    if ((design and spec.get("runner_gui_profile")) or not path or Path(path).is_absolute() or ".." in Path(path).parts
            or role in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", role)):
        return {"reason": "missing_or_invalid_base_gui_contract"}
    source = tmp / "plan.json"
    source.write_bytes(subprocess.run(
        ["git", "-C", repo, "cat-file", "blob", f"{identity.get('policy_commit', identity['base_sha'])}:{path}"],
        check=True, capture_output=True, timeout=30, env=repo_profile.clean_git_env(),
    ).stdout)
    raw = json.loads(source.read_bytes())
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        return {"reason": "invalid_base_gui_contract"}
    root = config.state_dir.resolve() / "merge-gui"
    # A remote mirror can supply signed reports, never its own trust anchors.
    trust = (trusted_state_dir or config.state_dir).resolve() / "merge-gui"
    if trust.is_relative_to(repo) or (trusted_state_dir is not None and spec.get("runner_gui_profile")):
        return {"reason": "untrusted_gui_mirror"}
    folder = root / sha / role
    inputs = [folder / "artifact-id"]
    if spec.get("runner_gui_profile"):
        inputs.append(folder / "source-run-id")
    else:
        inputs.extend([trust / "allowed_signers", folder / "results.json", folder / "results.json.sig"])
    if root.is_relative_to(repo) or any(p.resolve() != p for p in inputs):
        return {"reason": "untrusted_gui_input_path"}
    if not all(p.is_file() for p in inputs):
        return {"reason": "missing_gui_evidence"}
    artifact = _read_evidence(folder / "artifact-id", MAX_GUI_METADATA_BYTES).decode("utf-8").strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact):
        return {"reason": "invalid_gui_build"}
    plan_file, plan, contracts, error = verifiers._prepare_bound_acceptance_plan(
        config, plan_src=source, run={"current_sha": sha},
        default_owner=DEFAULT_GUI_OWNER if spec.get("runner_gui_profile") else role,
        artifact_id=artifact, reports_dir=tmp,
    )
    modes = {"native_visual", "web_visual"}
    if not design:
        modes |= {"native_interaction", "browser_interaction", "headless_interaction"}
    if (error or not contracts or plan.get("target_surface") not in ("browser", "native", "mixed")
            or not any(c.get("required", True) and c["mode"] in modes for c in plan["cases"])):
        return {"reason": "invalid_base_gui_contract"}

    if spec.get("runner_gui_profile"):
        canonical_root = deliver_repo_root or str(repo_profile.resolve_canonical_repo_root(Path(repo)))
        data, report_path = _runner_report(conn, config, canonical_root, identity, spec, folder, plan)
    else:
        report_path = folder / "results.json"
        # Authenticate exactly the bytes passed to acceptance-check. Never consult a
        # plan, key or report from the candidate checkout or operator approval.
        data = _read_evidence(report_path, MAX_GUI_RESULTS_BYTES)
        signature = tmp / "results.json.sig"
        signature.write_bytes(_read_evidence(folder / signature.name, 64 * 1024))
        verified = subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", str(trust / "allowed_signers"),
             "-I", role, "-n", "omb-merge-gui", "-s", str(signature)],
            input=data, capture_output=True, timeout=15, cwd=tmp,
        )
        if verified.returncode:
            return {"reason": "untrusted_gui_evidence"}
        report = json.loads(data)
        if (not isinstance(report, dict) or report.get("verdict") != "pass"
                or report.get("evidence_verified") is not True or report.get("unverified_items", []) != []):
            return {"reason": "gui_not_verified"}
        if design:
            skills = report.get("design_skill_sha256")
            required = set(spec.get("design_skills") or gui.get("design_skills") or ())
            if (report.get("strategy") != "gui-design" or not isinstance(skills, dict)
                    or not required.issubset(skills)
                    or any(not isinstance(v, str) or not re.fullmatch(r"[0-9a-f]{64}", v)
                           for v in skills.values())):
                return {"reason": "missing_gui_design_review"}
        for key, expected in (("base_sha", identity["base_sha"]), ("revision", sha),
                              ("target_surface", plan["target_surface"]), ("artifact_id", artifact)):
            if report.get(key) != expected:
                return {"reason": f"gui_{key}_mismatch"}
    results = tmp / "results.json"
    results.write_bytes(data)
    rc, output, _ = integrations.acceptance_check(config, str(plan_file), str(results))
    result = (output or {}).get("result") or {}
    if (rc or not output or output.get("status") != "ok" or result.get("phase") != "reported_results"
            or result.get("case_contract_sha256") != contracts or not result.get("required_cases")
            or result.get("reported_passed_cases", 0) < result["required_cases"]):
        return {"reason": "gui_acceptance_check_failed", "issues": result.get("issues", [])}
    return {"verdict": "pass", "checked_sha": sha, "artifact_id": artifact, "role": role,
            "target_surface": plan["target_surface"], "task_id": plan["task_id"],
            "evidence": [str(report_path)], "sha256": hashlib.sha256(data).hexdigest(),
            "unverified_items": [], "findings": []}
