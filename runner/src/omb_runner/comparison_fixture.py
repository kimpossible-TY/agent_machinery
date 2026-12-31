"""Fixed diagnostic run only in the offline probe container, never on the host."""
from contextlib import ExitStack
from hashlib import sha256
import json
import os
import sys
from unittest.mock import patch


def digest(text):
    return sha256(text.encode()).hexdigest()


def one_check(case, image, script):
    from test_merge_policy_gate import MergePolicyGateTest
    from omb_runner import integrations, merge_comparison

    hub = MergePolicyGateTest()
    try:
        hub.setUp()
        hub.git("switch", "-q", "-c", "reference")
        reference = hub.commit("src/feature.py", "n = 1")
        hub.git("switch", "-q", "candidate")
        hub.commit(script, "raise RuntimeError('diagnostic fixture must not run')")
        commands = case["commands"]
        profile = hub.profile()
        profile["verification_policy"]["stages"]["merge"]["test_commands"] = commands
        raw = json.dumps(profile)
        head = hub.commit(".omb-runner.json", raw)
        combined = hub.git("merge-tree", "--write-tree", head, reference)
        hub.git("switch", "-q", "main")
        hub.git("merge", "-q", "--no-ff", "--no-edit", head)
        candidate = hub.git("rev-parse", "HEAD")
        contract = dict(version=case["version"], base_sha=hub.base_sha, reference_sha=reference,
                        image=image, script=script, script_sha256=digest((hub.repo/script).read_text()),
                        controls=[], review_topics=["script purpose"])
        packet = dict(contract=contract, head_sha=head, combined_tree=combined,
                      profile_sha256=digest(raw), results=[])
        logs = ["test_one (Example.test_one) ... ok\n\nRan 1 test in 0.4s\n\nOK\n",
                "test_two (Example.test_two) ... FAIL\nFAIL: test_two (Example.test_two)\n"
                "AssertionError: 1 != 0\n\nRan 1 test in 0.2s\n\nFAILED (failures=1)\n"]
        for i, (name, command, log) in enumerate(zip(case["names"], commands, logs, strict=True)):
            pinned = log.replace("0.4s", "0s").replace("0.2s", "0s")
            spec = dict(name=name, tests=1, failures=i, command_sha256=digest(command),
                        transcript_sha256=digest(pinned))
            if case["roles"][i] is not None:
                spec["purpose"] = case["roles"][i]
            contract["controls"].append(spec)
            packet["results"].append(dict(log=log, log_sha256=digest(log), timed_out=False,
                                          command_sha256=digest(command), exit_code=i))
        directory = hub.state.parent.resolve() / "controls"
        directory.mkdir(mode=0o700)
        path = directory / (head+".json")
        path.write_text(json.dumps(packet))
        path.chmod(0o600)
        binding = {str(hub.repo.resolve()): dict(directory=str(directory),
                   contract_sha256=integrations.canonical_digest(contract))}
        with patch.dict(os.environ, {merge_comparison.VARIABLE: json.dumps(binding)}):
            rc, result = hub.merge_review(candidate, "--preview-policy")
        return dict(case=case["case"], preview=rc, reason=result.get("error"),
                    bound=bool((result.get("merge_candidate") or {}).get("comparison_sha256")),
                    executed=hub.test_marker.exists())
    finally:
        hub.doCleanups()


def main():
    sys.path[:0] = ["/r/runner/src", "/r/runner/test"]
    from runner_test_case import _isolated_host_tuning
    from omb_runner import cli_runner, verifiers

    with open("/r/cases.json", encoding="utf-8") as stream:
        spec = json.load(stream)
    with ExitStack() as stack:
        stack.enter_context(_isolated_host_tuning())
        for module in (cli_runner, verifiers):
            stack.enter_context(patch.object(module, "run_cli", side_effect=AssertionError("no execution")))
        print(json.dumps([one_check(case, spec["image"], spec["script"]) for case in spec["cases"]]))


if __name__ == "__main__":
    main()
