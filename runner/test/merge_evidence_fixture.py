"""Independent policy preview and a complete worker result for publisher tests."""
from copy import deepcopy


def packet(candidate, policy):
    preview = {
        "status": "preview",
        "merge_candidate": {"candidate_sha": candidate.merge, "base_sha": candidate.base,
                            "policy_sha256": policy, "policy_version": 1, "merge_findings_version": 2},
        "verification_plan": {"stage": "merge", "version": 1, "test_commands": ["make test"],
                              "verification_specs": [{"role": "code-reviewer", "strategy": "code-review-deep"}]},
    }
    proof = dict(checked_sha=candidate.merge, review_base_sha=candidate.base, verdict="pass",
                 evidence=["file"], findings=[], merge_findings_version=2, unverified_items=[])
    checks = {"verifying": {"code-reviewer": deepcopy(proof)},
              "repo_status": dict(head=candidate.merge, dirty=False, unexpected_paths=[]),
              "verification": [dict(command="make test", exit_code=0, timed_out=False, log_path="test.log")]}
    result = dict(merge_candidate=deepcopy(preview["merge_candidate"]),
                  verification_plan=deepcopy(preview["verification_plan"]), current_sha=candidate.merge,
                  base_sha=candidate.base, state="DONE", run_id="merge-1",
                  gate_summary=dict(passed=True, checks=checks, failures=[]),
                  verification_results={"code-reviewer": proof})
    return preview, result
