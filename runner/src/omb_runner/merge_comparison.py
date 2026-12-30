"""Read an operator-pinned control experiment. Never run proposed commands or grant a verdict."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from . import integrations, repo_profile, verification_policy
from .push_gate import RunnerError


VARIABLE = "OMB_MERGE_COMPARISON"
_LIMIT = 2 * 1024 * 1024
_RAN = re.compile(r"^(Ran \d+ tests? in )\d+(?:\.\d+)?s(?=\r?$)", re.M)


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
    return _git(repo, "cat-file", "blob", oid)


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


def _parse_command(command):
    """Statically tokenize the small shell command forms used by pinned controls.

    No expansion, substitution or execution is performed. Unsupported syntax is
    rejected rather than approximated.
    """
    if not isinstance(command, str) or not command.strip():
        raise ValueError("invalid command")
    if any(ch in command for ch in ("\0", "\n", "\r", "`", "$(")):
        raise ValueError("invalid command")
    tokens = []
    word = []
    have_word = False

    def flush():
        nonlocal have_word
        if have_word:
            tokens.append("".join(word))
            word.clear()
            have_word = False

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
    current = []
    pipe_from_prev = False
    for token in tokens:
        if token in ("|", "&&", "||", ";"):
            if not current:
                raise ValueError("invalid command")
            segments.append((current, pipe_from_prev))
            current = []
            pipe_from_prev = token == "|"
        else:
            current.append(token)
    if not current:
        raise ValueError("invalid command")
    segments.append((current, pipe_from_prev))
    return segments


def _docker_run_args(words, image):
    if len(words) < 3 or words[0] != "docker" or words[1] != "run":
        return None
    for index in range(2, len(words)):
        if words[index] == image:
            return words[index + 1:]
    return None


def _git_blob_script(words, script):
    if not words or words[0] != "git":
        return False
    try:
        index = words.index("cat-file")
    except ValueError:
        return False
    if (words[1:index] != ["--no-replace-objects"]):
        return False
    return words[index + 1:] == ["blob", "${OMB_DIFF_BASE}:" + script]


def _command_uses_image(command, image):
    for words, _ in _parse_command(command):
        if _docker_run_args(words, image) is not None:
            return True
    return False


def _command_runs_script(command, image, script):
    segments = _parse_command(command)
    allowed = {script, "./" + script}
    for index, (words, pipe_from_prev) in enumerate(segments):
        args = _docker_run_args(words, image)
        if args is None:
            continue
        if args and args[0] in allowed:
            return True
        interpreter = args[0].rsplit("/", 1)[-1] if args else ""
        if interpreter in ("python", "python3"):
            rest = args[1:]
            if "-c" in rest:
                rest = rest[:rest.index("-c")]
            if any(token in allowed for token in rest):
                return True
            if (pipe_from_prev and "-" in rest and index > 0
                    and _git_blob_script(segments[index - 1][0], script)):
                return True
    return False


def _control(config, tmp, commands, image, expected, row):
    label = expected["name"]
    _require(re.fullmatch("[a-z][a-z0-9_-]{0,39}", label))
    command = expected["command_sha256"]
    _require(command == row["command_sha256"] and _command_uses_image(commands[command], image))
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
    return dict(name=label, command_sha256=command, tests=tests, expected_failures=failures,
                exit_code=code, log_sha256=digest, transcript_sha256=expected["transcript_sha256"])


def _load(config, repo, identity, plan, root, pin):
    base, candidate = identity["base_sha"], identity["candidate_sha"]
    actual, parent, head = _git(repo, "rev-list", "-1", "--parents", candidate).decode().split()
    _require((actual, parent) == (candidate, base) and re.fullmatch("[0-9a-f]{40}", head))
    tree, head_tree = _git(repo, "rev-parse", candidate+"^{tree}", head+"^{tree}").decode().split()
    _require(tree == head_tree)
    packet, digest, path = _read(Path(root), repo, head)
    contract = packet["contract"]
    _require(integrations.canonical_digest(contract) == pin and type(contract["version"]) is int
             and contract["version"] == 1 and contract["base_sha"] == base and packet["head_sha"] == head)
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
                                                  changed_paths=paths, review_base=head)
        commands = {_digest(c.encode()): c for c in proposed["test_commands"]}
        expected, rows = contract["controls"], packet["results"]
        _require(isinstance(expected, list) and isinstance(rows, list) and 2 <= len(rows) == len(expected) <= 8)
        controls = [_control(config, Path(scratch)/"control.log", commands, image, spec, row)
                    for spec, row in zip(expected, rows)]
    _require(any(_command_runs_script(commands[s["command_sha256"]], image, script) for s in controls)
             and {s["exit_code"] for s in controls} == {0, 1}
             and len({s["name"] for s in controls}) == len({s["command_sha256"] for s in controls}) == len(controls))
    return dict(base_sha=base, head_sha=head, candidate_sha=candidate, candidate_tree=tree,
                policy_sha256=identity["policy_sha256"], plan_sha256=integrations.canonical_digest(plan),
                reference_sha=reference, combined_tree=combined, proposed_profile_sha256=packet["profile_sha256"],
                proposed_plan_sha256=integrations.canonical_digest(proposed), script=script, script_sha256=script_hash,
                image=image, contract_sha256=pin, packet_sha256=digest, packet=path,
                review_topics=topics, controls=controls)


def load(config, repo, identity, plan):
    """Only a controller selection for this canonical checkout enables the extra input."""
    if not identity or VARIABLE not in os.environ:
        return None
    try:
        selected = json.loads(os.environ[VARIABLE])
        _require(isinstance(selected, dict))
        repo = Path(repo).resolve()
        if str(repo) not in selected:
            return None
        entry = selected[str(repo)]
        return _load(config, repo, identity, plan, entry["directory"], entry["contract_sha256"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
            RecursionError, subprocess.SubprocessError, integrations.IntegrationError) as exc:
        raise RunnerError("invalid_merge_comparison") from exc


def _validate_done_completion(run, ctx):
    """One completion verdict policy for every merge review, comparison or not."""
    from .verifiers.merge_findings import MERGE_FINDINGS_VERSION, _classify_finding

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
    if merge.get("policy_sha256") != policy_digest(profile) or merge.get("policy_version") != policy.get("version"):
        fail()
    plan = ctx.get("verification_plan")
    if not isinstance(plan, dict) or plan.get("stage") != "merge":
        fail()
    changed_paths = plan.get("changed_paths")
    if not isinstance(changed_paths, list) or not all(isinstance(p, str) for p in changed_paths):
        fail()
    try:
        expected_plan = verification_policy.build_plan(
            policy, stage="merge", changed_paths=changed_paths, review_base=base,
        )
    except (ValueError, RunnerError):
        fail()
    if expected_plan != plan:
        fail()
    planned_commands = plan.get("test_commands")
    if not isinstance(planned_commands, list) or not all(isinstance(c, str) for c in planned_commands):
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
        if not isinstance(evidence, list) or not evidence:
            fail()
        findings = result.get("findings", [])
        if not isinstance(findings, list):
            fail()
        if spec.get("strategy") == "code-review-deep":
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
    if not isinstance(repo_status, dict) or repo_status.get("head") != candidate or repo_status.get("dirty") is not False:
        fail()
    verification = checks.get("verification")
    if not isinstance(verification, list) or any(not isinstance(row, dict) for row in verification):
        fail()
    if [row.get("command") for row in verification] != planned_commands:
        fail()
    if any(row.get("exit_code") != 0 or row.get("timed_out") is not False for row in verification):
        fail()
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
            or preflight.get("failures") != []
            or preflight.get("results") != verification):
        fail()
    if "merge_comparison" not in ctx and "comparison_sha256" not in merge and "merge_comparison" in checks:
        fail()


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
        summary = load(config, repo, identity, ctx.get("verification_plan"))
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
        _validate_done_completion(run, ctx)
