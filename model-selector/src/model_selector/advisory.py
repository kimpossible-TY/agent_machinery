"""Bounded choice-only stdin adapter for runner advisories. No assignment state."""
import argparse
import json
import re
import sys

from .choices import parse_choice
from .credentials import read_api_key
from .catalog_schema import json_loads_bounded
from .decision import MODEL, send_request

MAX_PACKET = 512 * 1024


def evaluate(packet, *, live=False):
    """Never mix fixture answers with a live call or emit raw provider bodies."""
    if not isinstance(packet, dict) or set(packet) != ({"request"} if live else {"request", "fixture"}):
        raise ValueError("invalid advisory source")
    request = packet["request"]
    if (not isinstance(request, dict) or set(request) != {"input", "questions"}
            or not isinstance(request["input"], str) or not request["input"]):
        raise ValueError("invalid advisory input")
    questions = request["questions"]
    if not isinstance(questions, dict) or not 1 <= len(questions) <= 128:
        raise ValueError("invalid advisory count")
    for name, spec in questions.items():
        if (not re.fullmatch(r"(plan|observed|case|egm)_[0-9]+", name)
                or not isinstance(spec, dict) or set(spec) != {"type", "instructions", "criteria"}
                or spec["type"] != "choice" or not isinstance(spec["instructions"], str)
                or not isinstance(spec["criteria"], dict) or not 2 <= len(spec["criteria"]) <= 255
                or not all(re.fullmatch(r"[a-z_0-9]{1,64}", k) and isinstance(v, str)
                           for k, v in spec["criteria"].items())):
            raise ValueError("invalid advisory question")
    if live:
        response = send_request({"model": MODEL, **request}, read_api_key(), timeout=12)
    else:
        response = packet["fixture"]
    if (not isinstance(response, dict) or not isinstance(response.get("answers"), dict)
            or response["answers"].keys() != questions.keys()):
        raise ValueError("unexpected advisory answers")
    result = {
        "model": MODEL, "simulation": not live, "execution_authorized": False,
        "answers": {key: parse_choice(response["answers"][key], spec["criteria"])
                    for key, spec in questions.items()},
    }
    if live and isinstance(response.get("usage"), dict):
        result["decision_usage"] = {
            k: v for k, v in response["usage"].items()
            if k in ("total_input_tokens", "total_output_tokens", "total_tokens") and type(v) is int and v >= 0
        }
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--live", action="store_true")
    source.add_argument("--fixture", action="store_true")
    parser.add_argument("--expected-model", help="Reject a mismatched client before reading credentials")
    args = parser.parse_args(argv)
    if (args.live or args.expected_model is not None) and args.expected_model != MODEL:
        return 2
    try:
        raw = sys.stdin.buffer.read(MAX_PACKET + 1)
        if len(raw) > MAX_PACKET:
            raise ValueError("advisory packet too large")
        result = evaluate(json_loads_bounded(raw), live=args.live)
        if args.fixture and args.expected_model is None:
            # Legacy fixture clients check this wire identifier even for simulations.
            result["model"] = "gemini-decision-1"
    except (ValueError, TypeError, OSError, KeyError, OverflowError, RecursionError):
        print(json.dumps({"status": "unavailable", "execution_authorized": False}))
        return 1
    print(json.dumps(result, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
