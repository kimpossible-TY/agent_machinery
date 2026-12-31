"""Read an operator-pinned control experiment. Never run proposed commands or grant a verdict."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from . import integrations, merge_tests, repo_profile, test_evidence, verification_policy, vm_context
from .push_gate import RunnerError


VARIABLE = "OMB_MERGE_COMPARISON"
_LIMIT = 2 * 1024 * 1024
_RAN = re.compile(r"^(Ran \d+ tests? in )\d+(?:\.\d+)?s(?=\r?$)", re.M)
_PURPOSES = frozenset({"unittest", "script", "git-stdin"})
_NAME_PURPOSES = {
    "experiments": "unittest",
    "assessment": "git-stdin",
}
_DOCKER_BOOL_FLAGS = frozenset({"--rm", "--init", "-i", "--interactive", "--read-only"})
_DOCKER_VALUE_OPTIONS = frozenset({
    "--pull",
    "--network",
    "--cap-drop",
    "--security-opt",
    "--tmpfs",
    "--mount",
    "-w",
    "--workdir",
    "-e",
    "--env",
    "--label",
    "-l",
})
_PYTHON_BOOL_FLAGS = frozenset({"-B", "-E", "-I", "-O", "-OO", "-S", "-s", "-u", "-v", "-q", "-P"})
_VAR_START = re.compile(r"[A-Za-z_]")
_VAR_CHAR = re.compile(r"[A-Za-z0-9_]")
_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class _Token:
    value: str
    expansions: tuple[str, ...] = ()


def _require(condition):
    if not condition:
        raise ValueError("invalid comparison")


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def policy_digest(profile):
    return _digest(json.dumps(profile, sort_keys=True, separators=(",", ":")).encode())


def _read(root, repo, head):
    # The operator owns both the directory and its contents. No PR-relative lookup.
    _require(root.is_absolute() and root.resolve(strict=True) == root and not root.is_relative_to(repo))
    info = root.stat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0)
    path = root / (head + ".json")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
        raw = stream.read(_LIMIT + 1)
    _require(0 < len(raw) <= _LIMIT)
    return json.loads(raw), _digest(raw), str(path)


def _git(repo, *args, **extra):
    env = repo_profile.clean_git_env()
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT="0",
               GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", **extra)
    return subprocess.run(["git", "--no-replace-objects", "-C", repo, *args],
                          capture_output=True, env=env, timeout=30, check=True).stdout


def _regular_blob(repo, rev, rel):
    entry = _git(repo, "ls-tree", "-z", rev, "--", rel)
    _require(entry.endswith(b"\0") and entry.count(b"\0") == 1)
    meta, sep, path = entry[:-1].partition(b"\t")
    _require(sep and path.decode() == rel)
    mode, kind, oid = meta.decode().split()
    _require(mode in ("100644", "100755") and kind == "blob" and re.fullmatch("[0-9a-f]{40}", oid))
    size = int(_git(repo, "cat-file", "-s", oid))
    _require(0 <= size <= _LIMIT)
    raw = _git(repo, "cat-file", "blob", oid)
    _require(len(raw) == size)
    return raw


def _combined(repo, scratch, head, reference):
    # Keep the merge and all new objects in a scratch repository with no checkout or hooks.
    objects = repo_profile.resolve_git_common_dir(repo) / "objects"
    _require(os.pathsep not in str(objects))
    _git(scratch, "init", "--bare", "--template=", "--quiet")
    args = dict(GIT_ALTERNATE_OBJECT_DIRECTORIES=str(objects))
    tree = _git(scratch, "merge-tree", "--write-tree", head, reference, **args).strip().decode()
    _require(re.fullmatch("[0-9a-f]{40}", tree))
    paths = _git(scratch, "diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z",
                 head, tree, "--", **args)
    _require(paths)
    return tree, paths.decode().rstrip("\0").split("\0")


def _parse_command_info(command):
    """Statically tokenize the small shell command forms used by pinned controls.

    No expansion, substitution or execution is performed. Unsupported syntax is
    rejected rather than approximated.
    """
    if not isinstance(command, str) or not command.strip():
        raise ValueError("invalid command")
    if any(tok in command for tok in ("\0", "\n", "\r", "`", "$(")):
        raise ValueError("invalid command")
    tokens = []
    word = []
    expansions = []
    have_word = False
    has_comment = False

    def flush():
        nonlocal have_word
        if have_word:
            tokens.append(_Token("".join(word), tuple(expansions)))
            word.clear()
            expansions.clear()
            have_word = False

    def consume_dollar(index):
        nonlocal have_word
        if index + 1 >= len(command):
            raise ValueError("invalid command")
        nxt = command[index + 1]
        if nxt == "{":
            end = command.find("}", index + 2)
            if end == -1:
                raise ValueError("invalid command")
            name = command[index + 2:end]
            if not _VAR_NAME.fullmatch(name):
                raise ValueError("invalid command")
            expr = "${" + name + "}"
            word.append(expr)
            expansions.append(expr)
            have_word = True
            return end + 1
        if _VAR_START.match(nxt):
            end = index + 2
            while end < len(command) and _VAR_CHAR.match(command[end]):
                end += 1
            expr = command[index:end]
            word.append(expr)
            expansions.append(expr)
            have_word = True
            return end
        raise ValueError("invalid command")

    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch in " \t":
            flush()
            i += 1
        elif ch == "'":
            i += 1
            while i < n and command[i] != "'":
                word.append(command[i])
                i += 1
            if i >= n:
                raise ValueError("invalid command")
            have_word = True
            i += 1
        elif ch == '"':
            i += 1
            while i < n and command[i] != '"':
                if command[i] == "\\":
                    if i + 1 >= n:
                        raise ValueError("invalid command")
                    escaped = command[i + 1]
                    if escaped in '$`"\\':
                        word.append(escaped)
                    else:
                        word.append("\\")
                        word.append(escaped)
                    i += 2
                elif command[i] == "$":
                    i = consume_dollar(i)
                else:
                    word.append(command[i])
                    i += 1
            if i >= n:
                raise ValueError("invalid command")
            have_word = True
            i += 1
        elif ch == "\\":
            if i + 1 >= n:
                raise ValueError("invalid command")
            word.append(command[i + 1])
            have_word = True
            i += 2
        elif ch == "$":
            i = consume_dollar(i)
        elif ch == "|":
            flush()
            i += 1
            if i < n and command[i] == "|":
                tokens.append("||")
                i += 1
            else:
                tokens.append("|")
        elif ch == "&":
            flush()
            i += 1
            if i < n and command[i] == "&":
                tokens.append("&&")
                i += 1
            else:
                raise ValueError("invalid command")
        elif ch == ";":
            flush()
            tokens.append(";")
            i += 1
        elif ch == "#" and not have_word:
            has_comment = True
            break
        elif ch in "()<>":
            raise ValueError("invalid command")
        else:
            word.append(ch)
            have_word = True
            i += 1
    flush()
    if not tokens:
        raise ValueError("invalid command")
    segments = []
    operators = []
    current = []
    for token in tokens:
        if isinstance(token, str):
            if not current:
                raise ValueError("invalid command")
            segments.append(current)
            operators.append(token)
            current = []
        else:
            current.append(token)
    if not current:
        raise ValueError("invalid command")
    segments.append(current)
    return segments, operators, has_comment


def _parse_command(command):
    segments, operators, _has_comment = _parse_command_info(command)
    result = []
    for idx, seg in enumerate(segments):
        pipe_from_prev = idx > 0 and operators[idx - 1] == "|"
        result.append(([tok.value for tok in seg], pipe_from_prev))
    return result


def _valid_mount_value(value, expansions):
    if not value:
        return False
    if not expansions:
        return "$PWD" not in value
    return expansions == ("$PWD",) and "src=$PWD" in value.split(",")


def _parse_docker_run(tokens, image):
    if (len(tokens) < 3 or tokens[0].value != "docker" or tokens[1].value != "run"
            or tokens[0].expansions or tokens[1].expansions):
        return None
    stdin_attached = False
    i = 2
    while i < len(tokens):
        tok = tokens[i]
        if tok.value in _DOCKER_BOOL_FLAGS:
            if tok.expansions:
                return None
            if tok.value in ("-i", "--interactive"):
                stdin_attached = True
            i += 1
            continue
        if tok.value in _DOCKER_VALUE_OPTIONS:
            if tok.expansions or i + 1 >= len(tokens):
                return None
            val_tok = tokens[i + 1]
            if not val_tok.value:
                return None
            if tok.value == "--mount":
                if not _valid_mount_value(val_tok.value, val_tok.expansions):
                    return None
            elif val_tok.expansions:
                return None
            i += 2
            continue
        if tok.value.startswith("--") and "=" in tok.value:
            opt, val = tok.value.split("=", 1)
            if opt not in _DOCKER_VALUE_OPTIONS or not val:
                return None
            if opt == "--mount":
                if not _valid_mount_value(val, tok.expansions):
                    return None
            elif tok.expansions:
                return None
            i += 1
            continue
        if tok.value.startswith("-"):
            return None
        if tok.expansions or tok.value != image:
            return None
        return tokens[i + 1:], stdin_attached
    return None


def _docker_run_args(tokens, image):
    parsed = _parse_docker_run(tokens, image)
    return None if parsed is None else parsed[0]


def _git_blob_script(tokens, script):
    if (len(tokens) != 5
            or any(tok.expansions for tok in tokens[:4])
            or [tok.value for tok in tokens] != [
                "git", "--no-replace-objects", "cat-file", "blob", "${OMB_DIFF_BASE}:" + script,
            ]):
        return False
    return tokens[4].expansions == ("${OMB_DIFF_BASE}",)


def _classify_python_target(args, script, has_git_stdin):
    if any(tok.expansions for tok in args):
        return None
    rest = [tok.value for tok in args[1:]]
    idx = 0
    while idx < len(rest) and rest[idx] in _PYTHON_BOOL_FLAGS:
        idx += 1
    if idx >= len(rest):
        return None
    target = rest[idx]
    if target == "-m":
        if has_git_stdin or idx + 1 >= len(rest):
            return None
        return "unittest" if rest[idx + 1] == "unittest" else None
    if target == "-":
        return "git-stdin" if has_git_stdin else None
    if target.startswith("-") or has_git_stdin:
        return None
    return "script" if target in (script, "./" + script) else None


def _classify_command_purpose(command, image, script, *, version=None, name=None):
    segments, operators, has_comment = _parse_command_info(command)
    if has_comment:
        return None
    if len(segments) == 1:
        docker_tokens = segments[0]
        has_git_stdin = False
    elif len(segments) == 2 and operators == ["|"]:
        if not _git_blob_script(segments[0], script):
            return None
        docker_tokens = segments[1]
        has_git_stdin = True
    else:
        return None
    parsed = _parse_docker_run(docker_tokens, image)
    if parsed is None:
        return None
    args, stdin_attached = parsed
    if not args or any(tok.expansions for tok in args):
        return None
    if has_git_stdin and not stdin_attached:
        return None
    interpreter = args[0].value.rsplit("/", 1)[-1]
    if interpreter in ("python", "python3"):
        return _classify_python_target(args, script, has_git_stdin)
    if has_git_stdin:
        return None
    values = [tok.value for tok in args]
    if values == ["unit"]:
        return (
            "unittest"
            if type(version) is int and version == 1 and type(name) is str and name == "positive"
            else None
        )
    if values[0] in (script, "./" + script):
        return "script"
    return None


def _command_uses_image(command, image):
    segments, operators, has_comment = _parse_command_info(command)
    if has_comment:
        return False
    if len(segments) == 1:
        return _docker_run_args(segments[0], image) is not None
    if len(segments) == 2 and operators == ["|"]:
        return _docker_run_args(segments[1], image) is not None
    return False


def _command_runs_script(command, image, script):
    return _classify_command_purpose(command, image, script) in ("script", "git-stdin")


def _control(config, tmp, commands, image, script, version, expected, row):
    label = expected["name"]
    _require(isinstance(label, str) and re.fullmatch("[a-z][a-z0-9_-]{0,39}", label))
    command = expected["command_sha256"]
    _require(isinstance(command, str) and command == row["command_sha256"] and command in commands)
    purpose = _classify_command_purpose(
        commands[command], image, script, version=version, name=label,
    )
    _require(purpose in _PURPOSES)
    if version == 2:
        _require("purpose" in expected)
    if "purpose" in expected:
        declared = expected["purpose"]
        _require(isinstance(declared, str) and declared in _PURPOSES and declared == purpose)
    if label in _NAME_PURPOSES:
        _require(purpose == _NAME_PURPOSES[label])
    log = row["log"]
    digest = _digest(log.encode())
    _require(row["log_sha256"] == digest and row["timed_out"] is False)
    # Ignore elapsed time and Python's random temporary directory in traceback
    # locations only. Keep test identifiers, assertion messages and raw hashes.
    canonical, n = _RAN.subn(r"\g<1>0s", log)
    canonical = re.sub(r'^  File "/tmp/tmp[a-z0-9_]{8}/', '  File "/tmp/tmp*/', canonical, flags=re.M)
    _require(n == 1 and _digest(canonical.encode()) == expected["transcript_sha256"])
    tests, failures, code = expected["tests"], expected["failures"], row["exit_code"]
    _require(type(tests) is int and tests > 0 and type(failures) is int and failures >= 0
             and type(code) is int and code == int(failures > 0))
    tmp.write_bytes(log.encode())
    rc, doc, _ = integrations.test_log_unittest(config, str(tmp), code)
    result = doc["result"]
    _require(result["exit_code"] == code and result["tests"] == tests and result["format"] == "unittest")
    if failures:
        _require(result["test_status"] == "failed" and result["counts"] == {"failures": failures}
                 and len(re.findall("^FAIL: ", log, re.M)) == failures)
    else:
        _require(rc == 0 and doc["status"] == "ok" and result["test_status"] == "passed" and not result["counts"])
    return dict(name=label, purpose=purpose, command_sha256=command, tests=tests, expected_failures=failures,
                exit_code=code, log_sha256=digest, transcript_sha256=expected["transcript_sha256"])


def _load(config, repo, identity, plan, root, pin):
    base, candidate = identity["base_sha"], identity["candidate_sha"]
    actual, parent, head = _git(repo, "rev-list", "-1", "--parents", candidate).decode().split()
    _require((actual, parent) == (candidate, base) and re.fullmatch("[0-9a-f]{40}", head))
    tree, head_tree = _git(repo, "rev-parse", candidate+"^{tree}", head+"^{tree}").decode().split()
    _require(tree == head_tree)
    packet, digest, path = _read(Path(root), repo, head)
    contract = packet["contract"]
    version = contract["version"]
    _require(integrations.canonical_digest(contract) == pin and type(version) is int
             and version in (1, 2) and contract["base_sha"] == base and packet["head_sha"] == head)
    reference = contract["reference_sha"]
    script = contract["script"]
    image = contract["image"]
    _require(re.fullmatch("[0-9a-f]{40}", reference) and re.fullmatch(r"[\w./-]+@sha256:[0-9a-f]{64}", image)
             and re.fullmatch(r"[\w./-]+", script)
             and not any(part in ("", ".", "..") for part in script.split("/")))
    topics = contract.get("review_topics", [])
    _require(isinstance(topics, list) and len(topics) <= 4
             and all(re.fullmatch(r"[\w ./·()-]{1,96}", item) for item in topics))
    script_hash = _digest(_regular_blob(repo, head, script))
    profile = _regular_blob(repo, head, ".omb-runner.json")
    _require(script_hash == contract["script_sha256"] and _digest(profile) == packet["profile_sha256"])
    with tempfile.TemporaryDirectory() as scratch:
        combined, paths = _combined(repo, scratch, head, reference)
        _require(combined == packet["combined_tree"] and script not in paths and ".omb-runner.json" not in paths)
        proposed = verification_policy.build_plan(json.loads(profile)["verification_policy"], stage="merge",
                                                  changed_paths=paths, review_base=head,
                                                  merge_tree=(repo, reference))
        commands = {_digest(c.encode()): c for c in proposed["test_commands"]}
        expected, rows = contract["controls"], packet["results"]
        _require(isinstance(expected, list) and isinstance(rows, list) and 2 <= len(rows) == len(expected) <= 8)
        controls = [_control(config, Path(scratch)/"control.log", commands, image, script, version, spec, row)
                    for spec, row in zip(expected, rows)]
    _require(any(s["purpose"] == "unittest" and s["exit_code"] == 0 for s in controls)
             and any(s["purpose"] in ("script", "git-stdin") for s in controls)
             and {s["exit_code"] for s in controls} == {0, 1}
             and len({s["name"] for s in controls}) == len({s["command_sha256"] for s in controls}) == len(controls))
    return dict(base_sha=base, head_sha=head, candidate_sha=candidate, candidate_tree=tree,
                policy_sha256=identity["policy_sha256"], plan_sha256=integrations.canonical_digest(plan),
                reference_sha=reference, combined_tree=combined, proposed_profile_sha256=packet["profile_sha256"],
                proposed_plan_sha256=integrations.canonical_digest(proposed), script=script, script_sha256=script_hash,
                image=image, contract_sha256=pin, packet_sha256=digest, packet=path,
                review_topics=topics, controls=controls)


def load(config, repo, identity, plan, *, selection_root=None):
    """Only a controller selection for this canonical checkout enables the extra input."""
    if not identity or VARIABLE not in os.environ:
        return None
    try:
        selected = json.loads(os.environ[VARIABLE])
        _require(isinstance(selected, dict))
        repo = Path(repo).resolve()
        key = str(Path(selection_root).resolve()) if selection_root is not None else str(repo)
        if key not in selected:
            return None
        entry = selected[key]
        return _load(config, repo, identity, plan, entry["directory"], entry["contract_sha256"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
            RecursionError, subprocess.SubprocessError, integrations.IntegrationError) as exc:
        raise RunnerError("invalid_merge_comparison") from exc


def _valid_test_log(row, expected_format, log_path, fail):
    saved = row.get("test_log")
    if not isinstance(saved, dict) or saved.get("status") != "ok":
        fail()
    result = saved.get("result")
    if not test_evidence.passing_totals(result, expected_format):
        fail()
    filename = result.get("file")
    if (not isinstance(filename, str) or not filename.strip()
            or os.path.realpath(filename) != os.path.realpath(log_path)):
        fail()


def _invariants(profile, changed, preflight, checks, fail):
    """Both copies must describe every selected invariant, in execution order."""
    expected = [(rule["name"], cmd, rule.get("enforcement") != "warn")
                for rule in repo_profile.match_invariant_rules(profile, changed, scope="gating")
                for cmd in rule.get("commands", [])]
    rows = preflight.get("invariant_results")
    if (not isinstance(rows, list) or len(rows) != len(expected)
            or integrations.canonical_digest(rows) != integrations.canonical_digest(checks.get("repo_invariants"))):
        fail()
    for row, (name, command, blocking) in zip(rows, expected):
        if (not isinstance(row, dict) or row.get("rule") != name or row.get("command") != command
                or type(row.get("exit_code")) is not int or type(row.get("timed_out")) is not bool
                or not isinstance(row.get("log_path"), str) or not row["log_path"].strip()
                or (blocking and (row["exit_code"] != 0 or row["timed_out"]))):
            fail()


def _validate_done_completion(run, ctx, *, repo_root=None):
    """One completion verdict policy for every merge review, comparison or not."""
    from .verifiers.common import collect_changed_paths
    from .verifiers.merge_findings import MERGE_FINDINGS_VERSION, _classify_finding, _missing_evidence_paths

    def fail():
        raise RunnerError("stale_merge_review")

    merge = ctx.get("merge_candidate")
    if not isinstance(merge, dict) or not merge:
        fail()
    if merge.get("merge_findings_version") != MERGE_FINDINGS_VERSION:
        fail()
    base, candidate = merge.get("base_sha"), merge.get("candidate_sha")
    if not isinstance(base, str) or not isinstance(candidate, str):
        fail()
    if run.get("base_sha") != base or run.get("current_sha") != candidate:
        fail()
    review_base = ctx.get("review_base_sha")
    if review_base is not None and review_base != base:
        fail()
    profile = ctx.get("verification_repo_profile")
    if not isinstance(profile, dict):
        fail()
    policy = profile.get("verification_policy")
    if not isinstance(policy, dict) or ctx.get("verification_policy") != policy:
        fail()
    plan = ctx.get("verification_plan")
    if not isinstance(plan, dict) or plan.get("stage") != "merge":
        fail()
    repo = Path(repo_root or run["repo_root"])
    try:
        trusted = repo_profile.load_merge_policy_profile(repo, merge.get("policy_commit", base))
        vm = ctx.get("vm_inputs")
        if vm:
            vm_context.validate_merge_profile(vm, trusted)
        if (profile != (vm["profile"] if vm else trusted)
                or merge.get("policy_sha256") != policy_digest(trusted)
                or merge.get("policy_version") != policy.get("version")):
            fail()
        changed_paths = collect_changed_paths(repo, base, candidate, merge=True)
        expected_plan = verification_policy.build_plan(
            policy, stage="merge", changed_paths=changed_paths, review_base=base, merge_tree=(repo, candidate),
        )
    except (AttributeError, ValueError, OSError, TypeError, KeyError, subprocess.SubprocessError):
        fail()
    if expected_plan != plan:
        fail()
    planned_commands = plan.get("test_commands")
    if not isinstance(planned_commands, list) or not all(isinstance(c, str) for c in planned_commands):
        fail()
    strict_unittest = ctx.get("strict_unittest_log", False)
    if not isinstance(strict_unittest, bool):
        fail()

    specs = ctx.get("verification_specs")
    results = ctx.get("verification_results")
    if not isinstance(specs, list) or not isinstance(results, dict):
        fail()
    if "verification_specs" in plan and plan["verification_specs"] != specs:
        fail()
    for spec in specs:
        if not isinstance(spec, dict) or not isinstance(spec.get("role"), str):
            fail()
        if not spec.get("required", True):
            continue
        role = spec["role"]
        result = results.get(role)
        if not isinstance(result, dict) or result.get("verdict") != "pass":
            fail()
        if result.get("checked_sha") != candidate or result.get("unverified_items"):
            fail()
        evidence = result.get("evidence")
        if (not isinstance(evidence, list) or not evidence
                or not all(isinstance(e, str) and e.strip() for e in evidence)):
            fail()
        findings = result.get("findings", [])
        if not isinstance(findings, list):
            fail()
        if spec.get("strategy") == "code-review-deep":
            if _missing_evidence_paths(evidence, set(changed_paths)):
                fail()
            for item in findings:
                kind, _ = _classify_finding(item, role="synth")
                if kind not in ("nit", "follow_up"):
                    fail()
            if (result.get("merge_findings_version") != MERGE_FINDINGS_VERSION
                    or result.get("synthesizer_skipped")
                    or result.get("review_base_sha") != base):
                fail()

    gate = ctx.get("gate_summary")
    if not isinstance(gate, dict):
        fail()
    if "passed" not in gate or gate.get("passed") is not True:
        fail()
    if "failures" not in gate or gate.get("failures") != []:
        fail()
    checks = gate.get("checks")
    if not isinstance(checks, dict):
        fail()
    repo_status = checks.get("repo_status")
    if (not isinstance(repo_status, dict)
            or repo_status.get("head") != candidate
            or repo_status.get("dirty") is not False
            or ("unexpected_paths" in repo_status and repo_status.get("unexpected_paths") != [])):
        fail()
    verification = checks.get("verification")
    if not isinstance(verification, list) or any(not isinstance(row, dict) for row in verification):
        fail()
    if [row.get("command") for row in verification] != planned_commands:
        fail()
    for row in verification:
        command = row.get("command")
        exit_code = row.get("exit_code")
        if type(exit_code) is not int or exit_code != 0 or row.get("timed_out") is not False:
            fail()
        log_path = row.get("log_path")
        if not isinstance(log_path, str) or not log_path.strip():
            fail()
        log_format = integrations.detect_test_log_format(
            command, strict_unittest_log=strict_unittest,
        )
        if log_format is not None:
            _valid_test_log(row, log_format, log_path, fail)
        elif row.get("test_log") is not None:
            raw_tl = row.get("test_log")
            declared_fmt = (
                raw_tl.get("result", {}).get("format")
                if isinstance(raw_tl, dict) and isinstance(raw_tl.get("result"), dict)
                else None
            )
            if not isinstance(declared_fmt, str) or not declared_fmt:
                fail()
            _valid_test_log(row, declared_fmt, log_path, fail)
    if specs:
        verifying = checks.get("verifying")
        if not isinstance(verifying, dict):
            fail()
        if verifying != {spec["role"]: results.get(spec["role"]) for spec in specs}:
            fail()
    preflight = ctx.get("verification_preflight")
    if (not isinstance(preflight, dict)
            or preflight.get("base_sha") != base
            or preflight.get("candidate_sha") != candidate
            or preflight.get("dirty") is not False
            or not isinstance(preflight.get("fingerprint"), str)
            or re.fullmatch(r"[0-9a-f]{64}", preflight["fingerprint"]) is None
            or preflight.get("failures") != []
            or preflight.get("results") != verification):
        fail()
    _invariants(profile, changed_paths, preflight, checks, fail)
    if "merge_comparison" not in ctx and "comparison_sha256" not in merge and "merge_comparison" in checks:
        fail()


def has_successor(conn, previous_id, next_id):
    """A previous selection cannot hide a later failed comparison review."""
    from . import store
    try:
        successor = store.load_run(conn, next_id)
    except store.RunNotFoundError:
        return False
    return successor["context"].get("retry_of_comparison_change") == previous_id


def check_reselection(previous, repo):
    """Never return an old success on changed material, or forget a negative."""
    ctx = previous["context"]
    if previous["state"] != "DONE":
        raise RunnerError(f"unresolved_merge_review:{previous['run_id']}")
    _validate_done_completion(previous, ctx, repo_root=repo)
    summary = ctx.get("merge_comparison")
    saved = ctx["merge_candidate"].get("comparison_sha256")
    if (ctx["gate_summary"]["checks"].get("merge_comparison") != summary
            or (integrations.canonical_digest(summary) if summary is not None else None) != saved):
        raise RunnerError("stale_merge_comparison")


def recheck(config, run, repo_root=None):
    ctx = run["context"]
    if not isinstance(ctx, dict):
        return
    identity = ctx.get("merge_candidate")
    if not isinstance(identity, dict):
        # The normal checkpoint validator owns malformed merge identities.
        if "merge_comparison" in ctx:
            raise RunnerError("stale_merge_comparison")
        plan = ctx.get("verification_plan")
        if (run.get("state") == "DONE"
                and ("merge_candidate" in ctx
                     or str(run.get("run_id") or "").startswith("merge-")
                     or (isinstance(plan, dict) and plan.get("stage") == "merge"))):
            raise RunnerError("stale_merge_review")
        return
    if "comparison_sha256" in identity or "merge_comparison" in ctx:
        repo = run["repo_root"] if repo_root is None else repo_root
        # Cleanup removes the worktree, not the original controller selection.
        selection = (ctx.get("deliver_candidate_worktree")
                     if ctx.get("deliver_mode") and repo == ctx.get("deliver_objects_dir") else None)
        summary = load(config, repo, identity, ctx.get("verification_plan"), selection_root=selection)
        gate = ctx.get("gate_summary")
        state = run.get("state")
        if gate is not None and (not isinstance(gate, dict) or not isinstance(gate.get("checks"), dict)):
            raise RunnerError("stale_merge_comparison")
        init_gui_block = (
            state == "BLOCKED"
            and isinstance(gate, dict)
            and gate.get("passed") is False
            and set(gate["checks"]) == {"merge_gui"}
            and isinstance(gate.get("failures"), list)
            and bool(gate["failures"])
            and all(isinstance(f, dict) and f.get("gate") == "merge_gui" for f in gate["failures"])
        )
        comp_error = gate["checks"].get("merge_comparison_error") if isinstance(gate, dict) else None
        preflight = ctx.get("verification_preflight")
        preflight_failed_comparison_block = (
            state == "BLOCKED"
            and isinstance(gate, dict)
            and gate.get("passed") is False
            and "merge_comparison" not in gate["checks"]
            and isinstance(comp_error, str)
            and comp_error in ("invalid_merge_comparison", "stale_merge_comparison")
            and isinstance(gate.get("failures"), list)
            and any(
                isinstance(f, dict)
                and f.get("gate") == "merge_comparison"
                and f.get("reason") == comp_error
                for f in gate["failures"]
            )
            and isinstance(preflight, dict)
            and isinstance(preflight.get("failures"), list)
            and bool(preflight["failures"])
        )
        allowed_shas = {summary["candidate_sha"]} if summary else set()
        if summary and (state == "INIT" or (state == "BLOCKED" and (gate is None or init_gui_block))):
            allowed_shas.add(summary["base_sha"])
        if state == "DONE":
            gate_ok = (
                summary is not None
                and isinstance(gate, dict)
                and isinstance(gate.get("checks"), dict)
                and gate["checks"].get("merge_comparison") == summary
            )
        else:
            gate_ok = (
                gate is None
                or init_gui_block
                or preflight_failed_comparison_block
                or (summary is not None and isinstance(gate, dict)
                    and isinstance(gate.get("checks"), dict)
                    and gate["checks"].get("merge_comparison") == summary)
            )
        if (not summary or summary != ctx.get("merge_comparison")
                or run["base_sha"] != summary["base_sha"] or run["current_sha"] not in allowed_shas
                or not gate_ok
                or integrations.canonical_digest(summary) != identity.get("comparison_sha256")):
            raise RunnerError("stale_merge_comparison")
    if run.get("state") == "DONE":
        _validate_done_completion(run, ctx, repo_root=repo_root)
        if not merge_tests.matches(config, run, ctx, cached=True):
            raise RunnerError("stale_merge_test_evidence")
