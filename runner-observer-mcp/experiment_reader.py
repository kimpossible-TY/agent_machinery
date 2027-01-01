"""Separate local refetch boundary. Not exposed through events/list or an RPC route."""

import re

ALLOWED = ("agent_machinery", "finder-ranking", 1)


def get_experiment(journal, entry, allowed, subject, *, project, experiment_id, revision, occurrence):
    unavailable = {"status": "recheck_unavailable"}
    if (
        type(revision) is not int
        or (project, experiment_id, revision) != ALLOWED
        or (entry["project"], entry["id"], entry["revision"]) != ALLOWED
        or not isinstance(occurrence, str)
        or not re.fullmatch("exp_[0-9a-f]{32}", occurrence)
        or allowed(subject, "get_experiment", project) is not True
    ):
        return unavailable
    snapshot = journal.inspect(entry)["local"]
    if not snapshot or snapshot["occurrence"] != occurrence:
        return unavailable
    counts = snapshot["observation"]["counts"]
    return {
        "status": "current",
        "sequence": snapshot["sequence"],
        "reasons": snapshot["reasons"],
        "decision_due_at": snapshot["decision_due_at"],
        "counts": {
            key: counts[key] for key in ("rounds", "transitions", "residual_anchors") if key in counts
        },
        "role_proposed": entry["owner_role_proposed"],
        "next_action": entry["next_action"],
    }
