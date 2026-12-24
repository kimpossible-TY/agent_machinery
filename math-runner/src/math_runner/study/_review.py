"""Isolated bridge into the installed math-agent-linter venv. No authoring tools."""
import json
import sys

from math_agent_linter.review.engine import Plan


def main():
    packet = json.load(sys.stdin)
    results = []
    for batch in packet:
        plan = Plan("study-v1")
        keys = plan.add(batch["data"], batch["items"])
        # Live mode is only selected by the runner, never by the passage text.
        expected = batch.get("expected")
        result, _ = plan.evaluate(live=expected is not None, no_cache=True,
                                  show_input=expected is None, max_calls=1,
                                  expect_request_sha256=expected)
        if result["request_count"] != 1 or result["cache_hits"]:
            raise ValueError("Expected one fresh decision per packet")
        results.append({"keys": keys, **result})
    print(json.dumps(results, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
