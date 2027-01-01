"""Preview and run bounded, advisory-only study packets. No runner database."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
from uuid import uuid4

from .._publish import _new_file, open_directory, sync_directory
from ..config import MathRunnerConfig
from .design import schedule
from .metrics import validate
from .files import decode, digest, read


def _linter_python(config):
    """Use the interpreter of the configured math-agent-linter, never a fixed checkout path."""
    executable = Path(config.math_agent_linter_bin)
    if not executable.is_file():
        raise ValueError("Study preview and live calls need the configured math-agent-linter environment")
    for name in ("python", "python3"):
        sibling = executable.resolve().parent / name
        if sibling.is_file():
            return str(sibling)
    try:
        with executable.open("rb") as stream:
            first = stream.readline(512)
    except OSError as exc:
        raise ValueError("Cannot inspect the configured math-agent-linter environment") from exc
    if first.startswith(b"#!"):
        try:
            parts = shlex.split(first[2:].decode("utf-8", "replace").strip())
        except ValueError:
            parts = []
        if parts:
            interpreter = parts[0]
            if Path(interpreter).name == "env" and len(parts) > 1:
                interpreter = shutil.which(parts[1]) or parts[1]
            if Path(interpreter).is_file():
                return interpreter
    raise ValueError("Study preview and live calls need the configured math-agent-linter environment")


def review(packets, *, config=None):
    config = config or MathRunnerConfig.from_env()
    python = _linter_python(config)
    root = Path(config.math_agent_linter_bin).resolve().parent
    try:
        proc = subprocess.run(
            [python, "-IB", str(Path(__file__).with_name("_review.py"))],
            cwd=root, input=json.dumps(packets, ensure_ascii=False, allow_nan=False),
            capture_output=True, text=True, timeout=60, check=False,
        )
        if proc.returncode:
            raise ValueError("Decision adapter failed. Check the linter environment and packet size")
        return decode(proc.stdout)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Decision adapter timed out") from exc


def prepare(passages, seed, repeats, *, show_input=False, config=None):
    batches = schedule(passages, seed=seed, repeats=repeats)
    inputs = [{"data": d, "items": q} for d, q, _ in batches]
    previews = review(inputs, config=config)
    records, bound, size = [], [], 0
    for (_, _, labels), packet in zip(batches, previews, strict=True):
        if packet["status"] != "preview" or packet["call_count"] or len(packet["keys"]) != len(labels):
            raise ValueError("Invalid preview from review adapter")
        request, = packet["requests"]
        size += len(json.dumps(request, ensure_ascii=False).encode())
        records.append({
            "request_sha256": packet["request_sha256"],
            "labels": dict(zip(packet["keys"], labels, strict=True)),
        })
        bound.append(request)
    binding = {
        "format": "math-study-v1", "model": previews[0]["model"], "seed": seed,
        "repeats": repeats, "passage_sha256": [digest(s.encode()) for s in passages],
        "packets": records,
    }
    result = {
        **binding, "status": "preview", "request_sha256": digest(binding),
        "request_count": len(records), "request_bytes": size, "call_count": 0,
        "question_count": sum(len(r["labels"]) for r in records),
        "advisory_only": True, "gate_changed": False, "decision_source": "preview",
    }
    # Keep the v0.2 ledger identity. Only the top-level model name is removed
    # from the additional cross-version fingerprint. Question order matters.
    wire = [{k: v for k,v in packet.items() if k != "model"} for packet in bound]
    neutral = digest(json.dumps(wire, ensure_ascii=False, allow_nan=False,
                                separators=(",", ":")).encode())
    result["protocol"] = {"wire_sha256": neutral, "binding": digest([result["request_sha256"], neutral])}
    if show_input:
        result["requests"] = bound
    return result, inputs


def reserve(path, plan, cap, price=None, ceiling=None):
    """Reserve all calls before sending. Crashes never refund or retry a reservation."""
    if type(cap) is not int or not 1 <= cap <= 10000:
        raise ValueError("Live studies require --max-calls between 1 and 10000")
    if (price is None) != (ceiling is None):
        raise ValueError("Set both --cost-per-call-usd and --max-cost-usd")
    if price is not None:
        try:
            price, ceiling = Decimal(price), Decimal(ceiling)
            if not all(v.is_finite() and 0 < v <= 1_000_000 for v in (price, ceiling)):
                raise ValueError("Use finite positive cost bounds up to 1000000 USD")
        except InvalidOperation as exc:
            raise ValueError("Invalid cost bounds") from exc
    policy = {"max_calls": cap, "usd_per_call_bound": str(price), "max_usd": str(ceiling)}
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a+", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Budget ledger must be a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        stream.seek(0)
        used = 0
        for line in stream:
            row = decode(line)
            if (not isinstance(row, dict) or row.get("policy") != policy
                    or type(row.get("calls")) is not int or row["calls"] < 1):
                raise ValueError("Invalid or incompatible budget ledger")
            if row.get("request_sha256") == plan["request_sha256"]:
                raise ValueError("This study already has a reservation in this ledger")
            used += row["calls"]
        total = used + plan["request_count"]
        if total > cap or (price is not None and total*price > ceiling):
            raise ValueError("Study would exceed the shared call or cost budget")
        row = {"policy": policy, "calls": plan["request_count"], "reserved_total": total,
               "request_sha256": plan["request_sha256"], "time": datetime.now(timezone.utc).isoformat()}
        if price is not None:
            row["reserved_usd_bound"] = str(total*price)
        stream.write(json.dumps(row) + "\n")
        stream.flush()
        os.fsync(fd)
        sync_directory(Path(path).resolve().parent)
        return row


def evaluate(args, config=None):
    if args.live and args.expect_request_sha256 is None:
        raise ValueError("Preview first, then supply --expect-request-sha256")
    if args.live and (args.ledger is None or args.max_calls is None or args.output is None):
        raise ValueError("Live studies need --ledger, --max-calls and a new --output file")
    if not args.live and any(x is not None for x in (
            args.ledger, args.max_calls, args.cost_per_call_usd, args.max_cost_usd)):
        raise ValueError("Budget settings require --live")
    if args.study_command == "compare":
        texts = [read(f, 6000).decode() for f in args.files]
    else:
        texts = decode(read(args.bundle, 128 << 10))
        if not isinstance(texts, list) or len(texts) != 13:
            raise ValueError("Expected a JSON array of 13 passages in design order")
    report, inputs = prepare(texts, args.seed, args.repeats, show_input=args.show_input, config=config)
    if args.expect_request_sha256 is not None and args.expect_request_sha256 != report["request_sha256"]:
        raise ValueError("Request no longer matches the preview")
    if args.decision_file:
        saved = decode(read(args.decision_file))
        validate(saved)
        if saved["request_sha256"] != report["request_sha256"]:
            raise ValueError("Replay requires identical text, order, questions, seed and model")
        if saved.get("protocol", report["protocol"]) != report["protocol"]:
            raise ValueError("Recorded protocol does not match this preview")
        return {**saved, "status": "replayed", "decision_source": "replay",
                "protocol": report["protocol"],
                "recorded_calls": saved.get("recorded_calls", saved["call_count"]), "call_count": 0}
    if not args.live:
        return report
    if args.output.resolve() == args.ledger.resolve() or args.output.exists():
        raise ValueError("Use a fresh output path separate from the budget ledger")
    out_path = Path(args.output)
    with open_directory(out_path.parent) as dir_fd:
        name = out_path.name
        expected = None
        try:
            with _new_file(out_path, dir_fd=dir_fd) as placeholder:
                expected = os.fstat(placeholder.fileno())
            reservation = reserve(args.ledger, report, args.max_calls, args.cost_per_call_usd, args.max_cost_usd)
        except BaseException:
            try:
                if expected is not None and _unchanged(os.lstat(name, dir_fd=dir_fd), expected):
                    os.unlink(name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        report.update(status="incomplete", decision_source="gemini_api", reservation=reservation,
                      usage_reported={}, results=[])
        usage = Counter()

        def checkpoint():
            nonlocal expected
            expected = _checkpoint(dir_fd, name, expected, report)

        checkpoint()
        for packet, payload in zip(report["packets"], inputs, strict=True):
            try:
                result, = review([{**payload, "expected": packet["request_sha256"]}], config=config)
            except (OSError, ValueError) as exc:
                report["error_type"] = type(exc).__name__
                report["unconfirmed_packet"] = len(report["results"])
                break
            report["call_count"] += result["call_count"]
            usage.update(result.get("usage_reported", {}))
            report["usage_reported"] = dict(usage)
            if (result["status"] != "evaluated" or result["decision_source"] != "gemini_api"
                    or result["request_sha256"] != packet["request_sha256"]
                    or result["model"] != report["model"] or result["call_count"] != 1):
                report["error_type"] = result.get("error_type", "InvalidDecision")
                break
            report["results"].append(result["answers"])
            checkpoint()
        else:
            report["status"] = "evaluated"
            validate(report)
        checkpoint()
    return report


def _unchanged(current, expected):
    return (os.path.samestat(current, expected) and current.st_nlink == 1
            and current.st_size == expected.st_size and current.st_mtime_ns == expected.st_mtime_ns)


def _checkpoint(dir_fd, name, expected, report):
    """Keep the last confirmed decisions readable until the next snapshot is durable."""
    stage = Path(f".study-{uuid4().hex}")
    created = None
    try:
        with _new_file(stage, dir_fd=dir_fd, encoding="utf-8") as stream:
            created = os.fstat(stream.fileno())
            json.dump(report, stream, ensure_ascii=False, allow_nan=False)
        saved = os.lstat(stage, dir_fd=dir_fd)
        if not os.path.samestat(saved, created) or not _unchanged(os.lstat(name, dir_fd=dir_fd), expected):
            raise OSError("Study output changed during evaluation")
        os.replace(stage, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created = None
        os.fsync(dir_fd)
        return saved
    finally:
        if created is not None:
            try:
                if os.path.samestat(os.lstat(stage, dir_fd=dir_fd), created):
                    os.unlink(stage, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
