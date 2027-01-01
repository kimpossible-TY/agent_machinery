"""Host-owned comparison contract. Determine purpose without evaluating any shell input."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess

from . import deliver, merge_contract


_MOUNT = "type=bind,src=$PWD,dst=/candidate,readonly"
_IMAGE = re.compile(r"[\w./-]+@sha256:[0-9a-f]{64}", re.ASCII)
_SCRIPT = re.compile(r"[\w./-]+", re.ASCII)


def _need(ok, message):
    if not ok:
        raise ValueError(message)


def _docker(command, image):
    from .merge_comparison import _DOCKER_BOOL_FLAGS, _DOCKER_VALUE_OPTIONS

    # No command lists, substitutions, redirects, shell comments or nested launchers.
    _need(not any(c in command for c in "\n\r\0\\|;&<>#\x60")
          and "$" not in command.replace('"' + _MOUNT + '"', ""), "unsupported shell syntax")
    words = shlex.split(command)
    _need(words[:2] == ["docker", "run"], "expected docker run")
    index = 2
    interactive = False
    while index < len(words) and words[index].startswith("-"):
        flag = words[index]
        index += 1
        if flag in _DOCKER_BOOL_FLAGS:
            interactive |= flag in ("-i", "--interactive")
            continue
        if flag.startswith("--") and "=" in flag:
            flag, value = flag.split("=", 1)
        else:
            _need(index < len(words), "missing Docker option value")
            value = words[index]
            index += 1
        _need(flag in _DOCKER_VALUE_OPTIONS, "unsupported Docker option")
        _need(value and not value.startswith("-"), "missing Docker option value")
        if "$" in value:
            _need(flag == "--mount" and value == _MOUNT, "dynamic Docker option")
    _need(index < len(words) and words[index] == image, "expected pinned image at image position")
    return words[index+1:], interactive


def purpose(command, image, script, *, version=None, name=None):
    """Return one unambiguous role for a single operator-pinned command."""
    from .merge_comparison import _PYTHON_BOOL_FLAGS

    _need(isinstance(command, str) and isinstance(image, str) and _IMAGE.fullmatch(image)
          and isinstance(script, str) and _SCRIPT.fullmatch(script) and not script.startswith("-")
          and not set(script.split("/")).intersection({"", ".", ".."}), "invalid control identity")
    git = 'git --no-replace-objects cat-file blob "\x24{OMB_DIFF_BASE}:' + script + '"'
    pipe = "|" in command
    if pipe:
        source, command = command.split("|", 1)
        _need(source.strip() == git, "expected only the pinned Git script on stdin")
    args, interactive = _docker(command, image)
    _need(args, "missing program")
    paths = {script, "./"+script}
    if args[0] in paths and not pipe:
        return "script"
    if args == ["unit"] and not pipe:
        _need(version == 1 and name == "positive", "unexpected legacy test entry point")
        return "unittest"
    _need(args[0] in ("python", "python3"), "unsupported program")
    index = 1
    while index < len(args) and args[index] in _PYTHON_BOOL_FLAGS:
        index += 1
    _need(index < len(args), "missing Python execution target")
    target = args[index]
    if pipe:
        _need(interactive and target == "-", "Docker must forward stdin as the Python source")
        return "git-stdin"
    if target in paths:
        return "script"
    _need(args[index:index+2] == ["-m", "unittest"], "unexpected Python execution target")
    return "unittest"


def bind(contract, commands):
    """Validate each row independently before matching the experiment as a whole."""
    version = contract["version"]
    _need(type(version) is int and version in (1, 2), "unsupported comparison contract version")
    specs = contract["controls"]
    _need(2 <= len(specs) == len(commands) <= 8, "incomplete comparison")
    roles = {}
    seen = set()
    for spec, command in zip(specs, commands):
        name = spec["name"]
        sha = hashlib.sha256(command.encode()).hexdigest()
        _need(name not in roles and sha not in seen and sha == spec["command_sha256"],
              "duplicate or unpinned control")
        seen.add(sha)
        actual = purpose(command, contract["image"], contract["script"], version=version, name=name)
        if version == 2 or "purpose" in spec:
            _need(spec.get("purpose") == actual, "missing or incompatible control purpose")
        if name in ("experiments", "assessment"):
            _need(actual == {"experiments": "unittest", "assessment": "git-stdin"}[name],
                  "control has the wrong purpose")
        roles[name] = actual
    _need("unittest" in roles.values() and any(v in ("script", "git-stdin") for v in roles.values()),
          "expected distinct unit and script controls")
    return roles

def _packet(directory, checkout, head):
    root = Path(directory)
    _need(root.is_absolute() and root.resolve(strict=True) == root and not root.is_relative_to(checkout)
          and root.is_dir() and root.stat().st_uid == os.getuid() and not root.stat().st_mode & 0o077,
          "invalid comparison directory")
    _need(deliver._is_sha40(head), "invalid comparison head")
    path = root/(head+".json")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
              and 0 < info.st_size <= 2*1024*1024, "invalid comparison file")
        raw = stream.read(info.st_size+1)
        _need(len(raw) == info.st_size, "changed comparison file")
    return path, raw, json.loads(raw)


def observe(ctx, preview, *, result=None):
    """Recheck the operator's exact controls before a worker, on resume and at receipt use.

    The trusted base Runner owns policy matching, logs, proposed plan construction
    and the verdict. This only binds the roles of its selected commands.
    """
    try:
        selection = json.loads(os.environ.get("OMB_MERGE_COMPARISON", "{}"))
        _need(isinstance(selection, dict), "bad control selection")
        identity = preview["merge_candidate"]
        bound = identity.get("comparison_sha256")
        if not selection and not bound:
            return None
        repo = Path(ctx["deliver_candidate_worktree"]).resolve()
        if str(repo) not in selection:
            _need(not bound, "lost comparison selection")
            return None
        choice = selection[str(repo)]
        _need(bound and isinstance(choice, dict), "selection missing in trusted preview")
        head = ctx["deliver_current_head_sha"]
        path, raw, packet = _packet(choice["directory"], repo, head)
        contract = packet["contract"]
        pin = merge_contract.digest(contract)
        _need(choice["contract_sha256"] == pin and contract["base_sha"] == identity["base_sha"]
              and packet["head_sha"] == head, "unrelated comparison contract")
        from .merge_comparison import _regular_blob
        text = _regular_blob(ctx["deliver_objects_dir"], head, ".omb-runner.json")
        stage = json.loads(text)["verification_policy"]["stages"]["merge"]
        # The trusted preview selects the applicable controls. Reconstruct
        # their exact normalized text as verification_policy.build_plan does.
        groups = [stage.get("documentation_test_commands", []), stage.get("test_commands", [])]
        groups.extend(rule.get("test_commands", []) for rule in stage.get("rules", []))
        normalized = (command.strip() for group in groups for command in group)
        commands = {hashlib.sha256(c.encode()).hexdigest(): c for c in normalized}
        selected = [commands[spec["command_sha256"]] for spec in contract["controls"]]
        purposes = bind(contract, selected)
        packet_sha = hashlib.sha256(raw).hexdigest()
        if result is not None:
            summary = result["gate_summary"]["checks"]["merge_comparison"]
            _need(merge_contract.digest(summary) == bound and summary["packet_sha256"] == packet_sha
                  and summary["packet"] == str(path) and summary["contract_sha256"] == pin
                  and [(r["name"], r["command_sha256"], r["purpose"]) for r in summary["controls"]]
                  == [(s["name"], s["command_sha256"], purposes[s["name"]]) for s in contract["controls"]],
                  "role binding changed in review receipt")
        return dict(contract_sha256=pin, packet_sha256=packet_sha, purposes=purposes)
    except (KeyError, TypeError, AttributeError, ValueError, OSError, RuntimeError, RecursionError,
            subprocess.SubprocessError) as exc:
        raise merge_contract.Recheck("invalid or stale comparison purpose") from exc
