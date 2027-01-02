"""Merge-review evidence, independent of the worker and of permission to publish.

Publication requires complete, consistent evidence. An ordinary delivery may
separately check a corroborated defect for repair, never for publication.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re


MERGE_FINDINGS_VERSION = 2
GUI = frozenset({"gui-external", "gui-background", "gui-live", "gui-design"})


class Recheck(ValueError):
    """No publishable outcome. This exception grants no repair attempt."""


class PartialReview(Recheck):
    """Only the local coordinator can investigate these outstanding checks."""


def _require(condition, reason):
    if not condition:
        raise Recheck(reason)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _map(value, reason="malformed merge evidence"):
    _require(isinstance(value, dict), reason)
    return value


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def current_version(record):
    version = record.get("merge_findings_version") if isinstance(record, dict) else None
    return type(version) is int and version == MERGE_FINDINGS_VERSION


def role_error(spec, proof, candidate, base=None):
    error = _binding_error(spec, proof, candidate, base)
    if error:
        return error
    if proof.get("unverified_items") != []:
        return "incomplete_merge_evidence"
    if proof.get("verdict") == "fail" and (
        not isinstance(proof.get("findings"), list) or not any(map(_text, proof["findings"]))
    ):
        return "unconfirmed_merge_failure"
    if proof.get("verdict") not in ("pass", "fail"):
        return "incomplete_merge_evidence"
    return None


def _binding_error(spec, proof, candidate, base):
    if not isinstance(proof, dict):
        return "missing_merge_evidence"
    if spec.get("strategy") == "code-review-deep" and (
        not current_version(proof) or proof.get("synthesizer_skipped", False) is not False
    ):
        return "stale_merge_review"
    if (not candidate or proof.get("checked_sha") != candidate
            or (base and spec.get("strategy") == "code-review-deep" and proof.get("review_base_sha") != base)
            or ("role" in proof and proof["role"] != spec["role"])
            or proof.get("incomplete_reason")
            or not isinstance(proof.get("evidence"), list) or not proof["evidence"]
            or not all(_text(item) for item in proof["evidence"])):
        return "incomplete_merge_evidence"
    return None


def stale_checkpoint(ctx, *, completed=False):
    if "merge_candidate" not in ctx:
        return False
    identity = ctx["merge_candidate"]
    if not current_version(identity):
        return True
    results = ctx.get("verification_results", {})
    specs = ctx.get("verification_specs", [])
    if not isinstance(results, dict) or not isinstance(specs, list):
        return True
    for spec in specs:
        if not isinstance(spec, dict) or not _text(spec.get("role")):
            return True
        if not spec.get("required", True):
            continue
        proof = results.get(spec["role"])
        if not completed and (proof is None or isinstance(proof, dict) and proof.get("verdict") != "pass"):
            # A partial/incomplete record can be retained for diagnostics,
            # never published or counted as a confirmed failure here.
            continue
        if role_error(spec, proof, identity.get("candidate_sha"), identity.get("base_sha")) or proof["verdict"] != "pass":
            return True
    if completed:
        try:
            plan = _map(ctx.get("verification_plan"))
            gate = _map(ctx.get("gate_summary"))
            checks = _map(gate.get("checks"))
            _require(gate.get("passed") is True and gate.get("failures") == []
                     and plan.get("stage") == "merge" and plan.get("verification_specs") == specs,
                     "stale_merge_review")
            _require(not _test_failure(plan, checks), "stale_merge_review")
            _verify_checks(identity, specs, results, checks, False)
        except (KeyError, ValueError, TypeError):
            return True
    return False


def _plan(preview, base, head, candidate, policy):
    _require(_map(preview).get("status") == "preview", "missing trusted merge preview")
    identity = _map(preview.get("merge_candidate"))
    _require(current_version(identity), "stale_merge_review")
    _require(all(_text(sha) and re.fullmatch("[a-f0-9]{40}", sha) for sha in (base, head, candidate))
             and _text(policy) and re.fullmatch("[a-f0-9]{64}", policy)
             and identity.get("base_sha") == base and identity.get("head_sha", head) == head
             and identity.get("candidate_sha") == candidate and identity.get("policy_sha256") == policy
             and identity.get("policy_commit", base) == base, "wrong candidate or policy")
    plan = _map(preview.get("verification_plan"))
    specs, commands = plan.get("verification_specs"), plan.get("test_commands")
    _require(plan.get("stage") == "merge" and type(identity.get("policy_version")) is int
             and type(plan.get("version")) is int and plan["version"] == identity["policy_version"]
             and isinstance(specs, list) and isinstance(commands, list) and all(map(_text, commands))
             and (specs or commands), "missing merge plan")
    roles = set()
    for spec in specs:
        role = _map(spec).get("role")
        _require(_text(role) and role not in roles and _text(spec.get("strategy"))
                 and type(spec.get("required", True)) is bool, "invalid merge role")
        roles.add(role)
    return identity, plan


def validate_preview(preview, *, base, head, candidate, policy):
    _plan(preview, base, head, candidate, policy)


def _test_failure(plan, checks):
    from .test_evidence import passing_totals
    commands = plan["test_commands"]
    rows = checks.get("verification")
    _require(isinstance(rows, list) and len(rows) == len(commands), "missing merge test evidence")
    failed = False
    for command, row in zip(commands, rows):
        _require(_map(row).get("command") == command and row.get("timed_out") is False
                 and type(row.get("exit_code")) is int and _text(row.get("log_path")),
                 "incomplete merge test evidence")
        from .integrations import detect_test_log_format
        fmt = detect_test_log_format(command)
        if "test_log" in row or fmt and row["exit_code"] == 0:
            log = _map(row.get("test_log"), "missing merge test log")
            stats = _map(log.get("result"), "missing merge test totals")
            _require(log.get("status") == "ok" and passing_totals(stats, fmt or stats.get("format")),
                     "unverified merge test log")
        if row["exit_code"] != 0:
            _require(row["exit_code"] == 1, "indeterminate test process exit")
            failed = True
    return failed


def _envelope(code, result, preview, *, base, head, candidate, policy):
    """Bind the worker, plan and checkout before interpreting any command outcome."""
    expected, plan = _plan(preview, base, head, candidate, policy)
    identity = _map(_map(result).get("merge_candidate"))
    _require(current_version(identity), "stale_merge_review")
    _require(_text(result.get("run_id")) and result.get("current_sha") == candidate
             and result.get("base_sha") == base
             and canonical({k: v for k, v in identity.items() if k != "gui_sha256"}) == canonical(expected)
             and canonical(result.get("verification_plan")) == canonical(plan),
             "candidate or verification plan changed")
    state = result.get("state")
    gate = _map(result.get("gate_summary"))
    passed = state == "DONE" and code == 0 and gate.get("passed") is True
    failed = state in ("BLOCKED", "FAILED") and code == 1 and gate.get("passed") is False
    _require(type(code) is int and (passed or failed), "not a terminal merge verdict")
    failures = gate.get("failures")
    _require(isinstance(failures, list) and bool(failures) == failed, "inconsistent gate failures")
    checks = _map(gate.get("checks"))
    repo = _map(checks.get("repo_status"))
    _require(repo.get("head") == candidate and repo.get("dirty") is False
             and repo.get("unexpected_paths") == [], "review checkout changed")
    return identity, plan, checks, passed, failures


def command_timeout(code, result, preview, **target):
    """Recognize one interrupted command. Never issue a pass or failure here."""
    _, plan, checks, passed, failures = _envelope(code, result, preview, **target)
    commands = plan["test_commands"]
    rows = checks.get("verification")
    _require(not passed and result["state"] == "BLOCKED" and result.get("verification_results") == {}
             and not result.get("verifier_selections") and not checks.get("merge_gui")
             and isinstance(rows, list) and len(rows) == len(commands), "not a stopped preflight")
    interrupted = []
    for index, (cmd, row) in enumerate(zip(commands, rows)):
        if _map(row).get("timed_out") is True:
            _require(row.get("command") == cmd and type(row.get("exit_code")) is int
                     and row["exit_code"] == -1 and _text(row.get("log_path")) and "test_log" not in row,
                     "inconsistent command timeout")
            interrupted.append(index)
        else:
            _require(not _test_failure({"test_commands": [cmd]}, {"verification": [row]}),
                     "mixed preflight failure")
    _require(len(interrupted) == 1, "expected exactly one interrupted command")
    index = interrupted[0]
    roles = [s["role"] for s in plan["verification_specs"] if s.get("required", True)]
    expected = [dict(gate="verifying", role=r, verdict="missing", findings=[], evidence=[],
                     unverified_items=[r]) for r in roles]
    expected.append(dict(rows[index], gate="verification", reason="verification_command_failed"))
    _require(checks.get("verifying", {}) == dict.fromkeys(roles)
             and sorted(map(canonical, failures)) == sorted(map(canonical, expected)),
             "unrelated gate or verifier evidence")
    return index


def classify(code, result, preview, *, base, head, candidate, policy):
    """Return success/failure or raise Recheck, including on stale negative evidence."""
    identity, plan, checks, passed, failures = _envelope(
        code, result, preview, base=base, head=head, candidate=candidate, policy=policy)
    test_failed = _test_failure(plan, checks)
    results = _map(result.get("verification_results", {}))
    rejected = _verify_checks(identity, plan["verification_specs"], results, checks, test_failed)
    return _outcome(passed, test_failed, rejected, failures, checks)


def repair_review(code, result, preview, **target):
    """Validate the envelope only. Partial evidence cannot issue a publication Receipt."""
    identity, plan, checks, passed, failures = _envelope(code, result, preview, **target)
    _require(not passed and result["state"] == "BLOCKED" and not _test_failure(plan, checks),
             "expected a negative review after passing preflight")
    role = "code-reviewer"
    specs = plan["verification_specs"]
    spec = next((s for s in specs if s["role"] == role), None)
    results = _map(result.get("verification_results"))
    proof = _map(results.get(role))
    _require(spec and spec.get("required", True) and spec["strategy"] == "code-review-deep"
             and not _binding_error(spec, proof, target["candidate"], target["base"])
             and proof.get("role") == role and proof.get("verdict") == "fail"
             and isinstance(proof.get("unverified_items"), list) and proof["unverified_items"]
             and all(map(_text, proof["unverified_items"]))
             and isinstance(proof.get("findings"), list) and proof["findings"]
             and all(map(_text, proof["findings"])), "invalid partial deep review")
    failure = dict(gate="verifying", **{k: proof[k] for k in (
        "role", "verdict", "findings", "evidence", "unverified_items")})
    _require(canonical(failures) == canonical([failure])
             and canonical(_map(checks.get("verifying")).get(role)) == canonical(proof)
             and not _verify_checks(identity, [s for s in specs if s != spec], results, checks, False),
             "inconsistent or additional merge failures")
    return proof


def _verify_checks(identity, specs, results, checks, test_failed):
    candidate = identity["candidate_sha"]
    required = [s for s in specs if s.get("required", True)]
    gui = _map(checks.get("merge_gui", {}))
    rejected = set()
    for spec in required:
        role = spec["role"]
        proof = results.get(role)
        if test_failed and proof is None:
            # Preflight failure intentionally prevents all model dispatch.
            continue
        error = role_error(spec, proof, candidate, identity["base_sha"])
        if (error == "incomplete_merge_evidence" and role == "code-reviewer"
                and spec["strategy"] == "code-review-deep" and proof.get("verdict") == "fail"
                and proof.get("unverified_items")):
            raise PartialReview(error)
        _require(error is None, error)
        _require(canonical(_map(checks.get("verifying")).get(role)) == canonical(proof),
                 "verifier and gate evidence differ")
        if spec["strategy"] in GUI:
            entry = _map(gui.get(role), "missing merge GUI evidence")
            _require(identity.get("gui_sha256") == digest(gui)
                     and entry.get("verdict") == "pass" and entry.get("checked_sha") == candidate
                     and entry.get("evidence") and not entry.get("unverified_items"),
                     "inconsistent merge GUI evidence")
        if proof["verdict"] == "fail":
            rejected.add(role)
    return rejected


def _outcome(passed, test_failed, rejected, failures, checks):
    if passed:
        _require(not test_failed and not rejected, "gate contradicts checks")
        return "success"
    confirmed = False
    for item in failures:
        category = _map(item).get("gate")
        if category == "verification" and item.get("reason") == "verification_command_failed":
            _require(test_failed and any(r["exit_code"] == 1 and all(item.get(k) == v for k, v in r.items())
                                         for r in checks["verification"]), "test failure mismatch")
            confirmed = True
        elif category == "verifying" and item.get("verdict") == "missing" and test_failed:
            continue
        elif category == "verifying" and item.get("verdict") == "fail" and item.get("role") in rejected:
            confirmed = True
        else:
            raise Recheck("unconfirmed merge failure")
    _require(confirmed, "missing confirmed finding")
    return "failure"


@dataclass(frozen=True)
class Receipt:
    """Immutable record from an authorized receiver, never an execution grant."""

    packet: str

    @classmethod
    def issue(cls, code, result, preview, *, base, head, candidate, policy):
        subject = dict(base=base, head=head, candidate=candidate, policy=policy)
        outcome = classify(code, result, preview, **subject)
        return cls(canonical(dict(subject=subject, code=code, result=result,
                                  preview=preview, outcome=outcome)))

    def check(self, *, base, head, candidate, state):
        data = json.loads(self.packet)
        subject = data["subject"]
        _require((subject["base"], subject["head"], subject["candidate"]) == (base, head, candidate),
                 "review does not match publication target")
        outcome = classify(data["code"], data["result"], data["preview"], **subject)
        _require(state == outcome == data["outcome"], "cannot change a review verdict")
        result = data["result"]
        return dict(review_sha256=digest(data), plan_sha256=digest(data["preview"]["verification_plan"]),
                    policy_sha256=subject["policy"], reviewer_base=base, review_run_id=result["run_id"],
                    version=MERGE_FINDINGS_VERSION, roles=[s["role"] for s in
                    data["preview"]["verification_plan"]["verification_specs"] if s.get("required", True)])


def preflight_key(subject, plan, reviewer):
    """The plan pins command bytes (including any image digests), not paths of result files."""
    return digest(dict(target=subject, plan=digest(plan), reviewer=reviewer))


def unittest_failures(text, count):
    """Only a complete unittest assertion can be a candidate for repair.

    A reported deadline inside a failed assertion is a reason to hold. Neither
    a line of candidate output nor this diagnostic can turn a failure green.
    """
    parts = re.split(r"^FAIL: ", text, flags=re.M)
    _require(type(count) is int and count > 0 and len(parts) == count + 1
             and not re.search(r"^ERROR: ", text, re.M), "unverified unittest failure count")
    findings = []
    for block in parts[1:]:
        title, _, body = block.partition("\n")
        match = re.fullmatch(r"\S+ \(([^()\r\n]+)\)(?: (.+))?", title)
        errors = re.findall(r"^AssertionError(?:: (.*))?$", body, re.M)
        _require(match and len(errors) == 1 and "Traceback (most recent call last):" in body,
                 "missing unittest assertion evidence")
        message = errors[0]
        # Only compare the operands, never test names, arbitrary prose or log markers.
        deadline = bool(re.search(r"""^(?:['"]timed_out['"] != |.* != ['"]timed_out['"](?:$| : ))""", message))
        findings.append(dict(test=match[1], subtest=match[2], kind="deadline" if deadline else "assertion",
                             assertion_sha256=hashlib.sha256(message.encode()).hexdigest()))
    return findings


def preflight_decision(suites, *, prior_pass=False, replay=False):
    """Determine whether to spend a repair separately from the immutable gate verdict."""
    kinds = {failure["kind"] for suite in suites for failure in suite["failures"]}
    if not kinds:
        return "passed"
    _require(kinds in ({"deadline"}, {"assertion"}), "mixed or unknown preflight failures")
    _require(not replay, "official preflight failed on recheck")
    return "hold" if prior_pass or kinds == {"deadline"} else "repair"
