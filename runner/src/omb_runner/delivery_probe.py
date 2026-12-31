"""A fixed offline preview replay. Neither the operator nor a PR supplies a shell command."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from . import comparison_purpose, comparison_transport as transport, deliver, merge_contract, pr_ownership

NAME = "comparison-purpose-v2"
IMAGE = RUNTIME = transport.RUNTIME
SCRIPT = transport.SCRIPT
FIXTURE = Path(__file__).with_name("comparison_fixture.py")
EXPECTED_DEFECTS = ["compile-only", "ordinary-argument", "stdin-as-data"]
# Case labels, not derived from either parser's answer. A different mismatch is not this repair.
CONTINUATION_DEFECTS = [
    "absent-v1", "absent-v2", "label-v1", "label-v2", "argument-v1", "argument-v2",
    "compat-experiments-v1", "compat-positive-v2", "compat-experiments-v2",
]


def _need(ok, message):
    if not ok:
        raise ValueError(message)


def cases(*, extended):
    start = 'docker run --rm "' + IMAGE + '" '
    python = start + "python3 -I -B "
    pipe = 'git --no-replace-objects cat-file blob "\x24{OMB_DIFF_BASE}:' + SCRIPT + '" | '
    unit = start + "python3 -B -m unittest discover"
    forwarded = 'docker run --rm -i "' + IMAGE + '" python3 -I -B '
    entries = []

    def add(label, second, expected, *, first=unit, names=("positive", "negative"),
            version=1, roles=(None, None)):
        commands = [first, second]
        controls = []
        for name, cmd, role in zip(names, commands, roles, strict=True):
            spec = dict(name=name, command_sha256=sha256(cmd.encode()).hexdigest())
            if role is not None:
                spec["purpose"] = role
            controls.append(spec)
        try:
            comparison_purpose.bind(dict(version=version, controls=controls, image=IMAGE, script=SCRIPT), commands)
            accepted = True
        except ValueError:
            accepted = False
        _need(accepted is expected, "unexpected host reference decision for " + label)
        entries.append(dict(case=label, version=version, commands=commands, names=list(names),
                            roles=list(roles), expected=expected))

    add("direct", python+SCRIPT, True)
    add("relative", python+"./"+SCRIPT, True)
    add("stdin", pipe+forwarded+"-", True)
    add("compile-only", python+"-m py_compile "+SCRIPT, False)
    add("ordinary-argument", python+"runner/summary.py "+SCRIPT, False)
    add("stdin-as-data", pipe+forwarded+"runner/summary.py -", False)
    add("different-name", python+SCRIPT+".bak", False)
    if extended:
        add("image-as-option", "docker run --label "+IMAGE+" other python3 "+SCRIPT, False)
        add("unsupported-wrapper", start+"sh -c 'python3 "+SCRIPT+"'", False)
        add("entrypoint", "docker run --entrypoint echo "+IMAGE+" python3 "+SCRIPT, False)
        add("wrong-source", pipe.replace(SCRIPT, SCRIPT+".bak")+forwarded+"-", False)
        add("unrelated-control", python+SCRIPT, False, first=python+"other.py "+SCRIPT)
        names = ("experiments", "assessment")
        stdin = pipe+forwarded+"-"
        roles = ("unittest", "git-stdin")
        add("swapped", unit, False, first=stdin, names=names)
        add("named-v1", stdin, True, names=names)
        add("named-v2", stdin, True, names=names, version=2, roles=roles)
        add("wrong-purpose", stdin, False, version=2, roles=("unittest", "script"))
        add("missing-purpose", stdin, False, version=2, roles=(None, "git-stdin"))
        for name, argv, ok in transport.variants():
            cmd = pipe + " ".join(argv)
            add(name+"-v1", cmd, ok, names=names)
            add(name+"-v2", cmd, ok, names=names, version=2, roles=roles)
        legacy = "docker run "+IMAGE+" unit"
        add("compat-positive-v1", stdin, True, first=legacy)
        add("compat-experiments-v1", stdin, False, first=legacy, names=names)
        add("compat-positive-v2", stdin, False, first=legacy, version=2, roles=roles)
        add("compat-experiments-v2", stdin, False, first=legacy, names=names, version=2, roles=roles)
    return dict(image=IMAGE, script=SCRIPT, cases=entries)


def _identity():
    return dict(name=NAME, image=RUNTIME, fixture=sha256(FIXTURE.read_bytes()).hexdigest(),
                transport=sha256(Path(transport.__file__).read_bytes()).hexdigest(),
                reference=sha256(Path(comparison_purpose.__file__).read_bytes()).hexdigest(),
                driver=sha256(Path(__file__).read_bytes()).hexdigest())


def _files(objects, revision, directory, paths):
    """Read regular Git blobs only. No archive attributes, worktree metadata, filters or symlinks."""
    _need(deliver._is_sha40(revision), "bad probe revision")
    listing = deliver.clean_git(objects, "--no-replace-objects", "ls-tree", "-rlz", revision,
                                "--", *paths).stdout
    entries = []
    total = 0
    for line in listing.rstrip("\0").split("\0"):
        meta, name = line.split("\t", 1)
        mode, kind, oid, length = meta.split()
        _need(kind == "blob" and mode in ("100644", "100755") and deliver._is_sha40(oid)
              and re.fullmatch(r"[A-Za-z0-9_./+-]+", name)
              and not set(name.split("/")).intersection({"", ".", ".."}), "unsupported probe input")
        total += int(length)
        entries.append((name, mode, oid, int(length)))
    _need(entries and len(entries) <= 1200 and total <= 64*1024*1024, "unexpected probe input size")
    result = subprocess.run(["git", "--no-replace-objects", "-C", str(objects), "cat-file", "--batch"],
                            input="".join(x[2]+"\n" for x in entries).encode(), timeout=45, check=True,
                            env=dict(PATH=os.environ.get("PATH", os.defpath), GIT_CONFIG_NOSYSTEM="1",
                                     GIT_NO_LAZY_FETCH="1", GIT_CONFIG_GLOBAL=os.devnull), stdout=subprocess.PIPE)
    pos = 0
    for name, mode, oid, length in entries:
        header = f"{oid} blob {length}\n".encode()
        _need(result.stdout.startswith(header, pos), "incomplete probe blob")
        pos += len(header)
        dest = directory/name
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with dest.open("xb") as stream:
            stream.write(result.stdout[pos:pos+length])
        if mode == "100755":
            dest.chmod(0o700)
        pos += length + 1
    _need(pos == len(result.stdout), "unexpected probe data")


def _execute(directory):
    tag = "omb-purpose-" + uuid.uuid4().hex
    cmd = ["docker", "run", "--name", tag, "--rm", "--init", "--pull", "never",
           "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--pids-limit", "128", "--memory", "768m", "--cpus", "2",
           "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=256m", "--tmpfs", "/opt/homebrew/bin:rw,nosuid,nodev",
           "--mount", f"type=bind,src={directory},dst=/r,readonly", "-w", "/r/runner",
           "-e", "HOME=/tmp/home", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "AGENT_MACHINERY_ROOT=/r",
           "-e", "OMB_COMMON_BIN=/r/common-tools/bin/omb-common", RUNTIME, "sh", "-ec",
           "mkdir /tmp/home && ln -s /usr/local/bin/python3 /opt/homebrew/bin/python3 && "
           "exec timeout -k 3 120 python3 -I -B /r/probe.py"]
    owner = pr_ownership.current(required=False)
    if owner is not None:
        cmd = owner.command(cmd, step="comparison_purpose")
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL, stdout=output, stderr=errors)
        try:
            rc = proc.wait(timeout=145)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
            if proc.returncode != 0:
                subprocess.run(["docker", "rm", "-f", tag], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=20, check=False)
        if owner is not None:
            owner.require_drained()
        if rc:
            errors.seek(0)
            raise ValueError("isolated comparison preview failed: " + errors.read(1024).decode(errors="replace"))
        _need(output.tell() <= 16384 and not errors.tell(), "unexpected preview output")
        output.seek(0)
        return json.load(output)

def validate(report, target, *, extended):
    spec = cases(extended=extended)
    _need(report.get("probe") == _identity() and report["target"] == target
          and merge_contract.digest(report["spec"]) == merge_contract.digest(spec), "wrong probe or target")
    if extended:
        _need(merge_contract.digest(report.get("transport")) == merge_contract.digest(transport.expected()),
              "missing or inconclusive Docker transport")
    return _results(report, spec, extended)


def archived_defects(report, target):
    """Only authenticate history. This function cannot validate a fresh finding or grant a push."""
    if report["probe"]["name"] == NAME:
        return validate(report, target, extended=False)
    # Frozen v1 driver/fixture/reference identities and the exact seven-case intake, not its old pass rule.
    _need(report["target"] == target and
          merge_contract.digest(report["probe"]) == "8ee349421c2938c7c6a2602e3513cf73d5fa4a820011e0a053244912e8523bc2" and
          merge_contract.digest(report["spec"]) == "038c334c7e8fd8f40ce7fffa6855ba0f81b5a4805a722915a4051bd63d335fbe",
          "unknown historical diagnostic")
    return _results(report, report["spec"], False)


def _results(report, spec, extended):
    _need(type(report["results"]) is list and len(report["results"]) == len(spec["cases"]),
          "wrong result count")
    failures = []
    for case, result in zip(spec["cases"], report["results"], strict=True):
        allowed = dict(case=case["case"], preview=0, reason=None, bound=True, executed=False)
        denied = dict(case=case["case"], preview=2, reason="invalid_merge_comparison", bound=False, executed=False)
        _need(isinstance(result, dict) and merge_contract.digest(result) in
              (merge_contract.digest(allowed), merge_contract.digest(denied)), "inconclusive preview")
        if result["bound"] is not case["expected"]:
            failures.append(case["case"])
    fields = {"probe", "target", "spec", "results", "disagreements"}
    if extended:
        fields.add("transport")
    _need(set(report) == fields and report["disagreements"] == failures, "preview disagreement list changed")
    return failures


def replay(objects, target, *, extended):
    spec = cases(extended=extended)
    with tempfile.TemporaryDirectory(prefix="omb-probe-") as root:
        directory = Path(root).resolve()
        _files(objects, target["base"], directory, ["common-tools", "model-selector",
               "runner/test/runner_test_case.py", "runner/test/test_merge_policy_gate.py"])
        _files(objects, target["after"], directory, ["runner/src"])
        (directory/"probe.py").write_bytes(FIXTURE.read_bytes())
        (directory/"cases.json").write_text(json.dumps(spec))
        results = _execute(directory)
    _need(isinstance(results, list) and len(results) == len(spec["cases"])
          and all(isinstance(r, dict) and type(r.get("bound")) is bool for r in results),
          "unexpected preview result")
    report = dict(probe=_identity(), target=target, spec=spec, results=results,
                  disagreements=[case["case"] for case, row in zip(spec["cases"], results, strict=True)
                                 if row["bound"] is not case["expected"]])
    if extended:
        report["transport"] = transport.measure()
    validate(report, target, extended=extended)
    return report
