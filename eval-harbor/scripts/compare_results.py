#!/usr/bin/env python3
"""Aggregate and compare Harbor 3-arm benchmark results (Arm A vs Arm B vs Arm C)."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class TrialRecord:
    task_name: str
    arm_label: str
    passed: bool
    reported_done: bool
    retry_count: int
    cost_usd: float | None
    duration_sec: float | None
    omb_state: str | None
    selected_profile: str | None
    reward_valid: bool = True


def _parse_iso_duration(started_at: str | None, finished_at: str | None) -> float | None:
    if not isinstance(started_at, str) or not isinstance(finished_at, str):
        return None
    try:
        t0 = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        return max(0.0, (t1 - t0).total_seconds())
    except ValueError:
        return None


def _is_reward_valid(result: dict[str, Any]) -> bool:
    if result.get("reward_valid") is False:
        return False
    exc_info = result.get("exception_info")
    if isinstance(exc_info, dict):
        policy = exc_info.get("policy")
        if isinstance(policy, dict) and policy.get("has_valid_reward") is False:
            return False
    return True


def _extract_reward_passed(result: dict[str, Any]) -> bool:
    if not _is_reward_valid(result):
        return False
    verifier = result.get("verifier_result")
    if not isinstance(verifier, dict):
        return False
    rewards = verifier.get("rewards")
    if isinstance(rewards, dict) and rewards:
        vals = [
            v for v in rewards.values()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        ]
        if vals:
            return all(v >= 1.0 for v in vals)
    return False


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


MAX_JSON_BYTES = 16 * 1024 * 1024


def _read_bounded_json(path: Path, *, max_bytes: int | None = None) -> Any:
    limit = MAX_JSON_BYTES if max_bytes is None else max_bytes
    st = path.stat()
    if st.st_size > limit:
        raise ValueError(f"JSON artifact exceeds {limit} bytes: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _is_omb_runner_trial(result: dict[str, Any]) -> bool:
    config = result.get("config")
    agent_config = config.get("agent") if isinstance(config, dict) else None
    if isinstance(agent_config, dict):
        import_path = str(agent_config.get("import_path") or "")
        cfg_name = str(agent_config.get("name") or "")
        if "omb_harbor" in import_path or "omb_harbor" in cfg_name or cfg_name.startswith("omb-runner"):
            return True
        if cfg_name:
            return False
    agent_info = result.get("agent_info")
    agent_name = str(agent_info.get("name") or "") if isinstance(agent_info, dict) else ""
    return agent_name.startswith("omb-runner")


def _infer_arm_label(result: dict[str, Any], omb_summary: dict[str, Any] | None) -> str:
    agent_info = result.get("agent_info")
    if not isinstance(agent_info, dict):
        agent_info = {}
    agent_name = str(agent_info.get("name") or "unknown")
    model_info = agent_info.get("model_info")
    if not isinstance(model_info, dict):
        model_info = {}
    model_name = str(model_info.get("name") or "")

    # Never allow agent-writable files to reclassify a non-omb-runner baseline (e.g. codex).
    if not _is_omb_runner_trial(result):
        return f"{agent_name}:{model_name}" if model_name else agent_name

    # Prefer Harbor's own trial config and distinct agent class/name over agent-writable summary/metadata files.
    config = result.get("config")
    agent_config = config.get("agent") if isinstance(config, dict) else None
    kwargs = agent_config.get("kwargs") if isinstance(agent_config, dict) else None
    configured_arm = kwargs.get("arm") if isinstance(kwargs, dict) else None
    if configured_arm in ("fixed", "routed"):
        return f"omb-runner:{configured_arm}"
    cfg_ident = (
        f"{agent_config.get('name') or ''} {agent_config.get('import_path') or ''}"
        if isinstance(agent_config, dict)
        else ""
    )
    if agent_name == "omb-runner-fixed" or "OmbRunnerFixedAgent" in cfg_ident:
        return "omb-runner:fixed"
    if agent_name == "omb-runner-routed" or "OmbRunnerRoutedAgent" in cfg_ident:
        return "omb-runner:routed"

    if isinstance(omb_summary, dict) and omb_summary.get("arm") in ("fixed", "routed"):
        return f"omb-runner:{omb_summary['arm']}"

    agent_result = result.get("agent_result")
    meta = agent_result.get("metadata") if isinstance(agent_result, dict) else None
    if isinstance(meta, dict) and meta.get("arm") in ("fixed", "routed"):
        return f"omb-runner:{meta['arm']}"

    return f"{agent_name}:{model_name}" if model_name else agent_name


def load_trial_records(job_dir: Path) -> list[TrialRecord]:
    records: list[TrialRecord] = []
    for result_path in sorted(job_dir.glob("*/result.json")):
        try:
            data = _read_bounded_json(result_path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"unreadable trial result: {result_path}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"trial result must be a JSON object: {result_path}")

        task_name = str(data.get("task_name") or result_path.parent.name)
        is_omb = _is_omb_runner_trial(data)
        omb_summary_path = result_path.parent / "agent" / "omb-harbor-summary.json"
        omb_summary: dict[str, Any] | None = None
        if is_omb and omb_summary_path.is_file():
            try:
                loaded_summary = _read_bounded_json(omb_summary_path)
                if isinstance(loaded_summary, dict):
                    omb_summary = loaded_summary
            except (OSError, json.JSONDecodeError, ValueError):
                omb_summary = None

        reward_valid = _is_reward_valid(data)
        passed = _extract_reward_passed(data)
        exc_info = data.get("exception_info")
        agent_result = data.get("agent_result")
        if not isinstance(agent_result, dict):
            agent_result = {}
        meta = agent_result.get("metadata")
        if is_omb and not omb_summary and isinstance(meta, dict) and meta.get("arm") in ("fixed", "routed"):
            omb_summary = meta
        if is_omb and isinstance(omb_summary, dict):
            omb_state = str(omb_summary.get("omb_state") or "UNKNOWN")
            reported_done = omb_state == "DONE" and exc_info is None
            retry_count = _safe_nonneg_int(omb_summary.get("retry_count"))
            raw_profile = omb_summary.get("selected_profile")
            selected_profile = raw_profile if isinstance(raw_profile, str) else None
        else:
            omb_state = None
            reported_done = exc_info is None and not is_omb
            retry_count = 0
            selected_profile = None

        cost = agent_result.get("cost_usd")
        cost_usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
        duration_sec = _parse_iso_duration(
            data.get("started_at"), data.get("finished_at")
        )

        records.append(
            TrialRecord(
                task_name=task_name,
                arm_label=_infer_arm_label(data, omb_summary),
                passed=passed,
                reported_done=reported_done,
                retry_count=retry_count,
                cost_usd=cost_usd,
                duration_sec=duration_sec,
                omb_state=omb_state,
                selected_profile=selected_profile,
                reward_valid=reward_valid,
            )
        )
    return records


def _unique_trials(records):
    seen = set()
    for record in records:
        key = (record.task_name, record.arm_label)
        if key in seen:
            raise ValueError(f"duplicate benchmark sample for task {key[0]!r}, arm {key[1]!r}")
        seen.add(key)
        yield record


def summarize_by_arm(records: list[TrialRecord]) -> list[dict[str, Any]]:
    grouped: dict[str, list[TrialRecord]] = defaultdict(list)
    for rec in _unique_trials(records):
        grouped[rec.arm_label].append(rec)

    rows: list[dict[str, Any]] = []
    for arm in sorted(grouped):
        items = grouped[arm]
        n = len(items)
        scored = [r for r in items if r.reward_valid]
        n_invalid = n - len(scored)
        n_pass = sum(1 for r in scored if r.passed)
        n_reported_done = sum(1 for r in scored if r.reported_done)
        n_false_done = sum(1 for r in scored if r.reported_done and not r.passed)
        n_fix_loop_recovered = sum(
            1 for r in scored if r.passed and r.reported_done and r.retry_count > 0
        )
        costs = [r.cost_usd for r in items if r.cost_usd is not None]
        durs = [r.duration_sec for r in items if r.duration_sec is not None]

        rows.append(
            {
                "arm": arm,
                "tasks": n,
                "scored_tasks": len(scored),
                "invalid_rewards": n_invalid,
                "pass_rate": (n_pass / len(scored) * 100.0) if scored else 0.0,
                "false_done_rate": (
                    (n_false_done / n_reported_done * 100.0)
                    if n_reported_done
                    else 0.0
                ),
                "fix_loop_recovered": n_fix_loop_recovered,
                "avg_cost_usd": (sum(costs) / len(costs)) if costs else None,
                "avg_duration_sec": (sum(durs) / len(durs)) if durs else None,
            }
        )
    return rows


def compute_paired_discordant(
    records: list[TrialRecord], arm_a: str, arm_b: str
) -> dict[str, int]:
    by_task: dict[str, dict[str, TrialRecord]] = defaultdict(dict)
    for r in _unique_trials(records):
        if r.arm_label in (arm_a, arm_b):
            by_task[r.task_name][r.arm_label] = r

    both_pass = both_fail = a_only = b_only = 0
    for outcomes in by_task.values():
        if arm_a not in outcomes or arm_b not in outcomes:
            continue
        ra, rb = outcomes[arm_a], outcomes[arm_b]
        if not ra.reward_valid or not rb.reward_valid:
            continue
        pa, pb = ra.passed, rb.passed
        if pa and pb:
            both_pass += 1
        elif not pa and not pb:
            both_fail += 1
        elif pa and not pb:
            a_only += 1
        else:
            b_only += 1
    return {
        "paired_tasks": both_pass + both_fail + a_only + b_only,
        "both_pass": both_pass,
        "both_fail": both_fail,
        "a_only": a_only,
        "b_only": b_only,
    }


def format_markdown_report(records: list[TrialRecord]) -> str:
    rows = summarize_by_arm(records)
    lines = [
        "| Arm | Tasks | Invalid | Held-out Pass (%) | False-Done (%) | Fix-Loop Recovered | Avg Cost ($) | Avg Time (s) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        cost_str = f"${row['avg_cost_usd']:.3f}" if row["avg_cost_usd"] is not None else "n/a"
        dur_str = f"{row['avg_duration_sec']:.1f}" if row["avg_duration_sec"] is not None else "n/a"
        lines.append(
            f"| `{row['arm']}` | {row['tasks']} | {row['invalid_rewards']} | {row['pass_rate']:.1f}% | "
            f"{row['false_done_rate']:.1f}% | {row['fix_loop_recovered']} | {cost_str} | {dur_str} |"
        )

    arms = [r["arm"] for r in rows]
    if len(arms) >= 2:
        lines.append("")
        lines.append("### Paired Discordant Counts (McNemar inputs)")
        lines.append("")
        lines.append("| Pair (A vs B) | Paired | Both Pass | A only | B only | Both Fail |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
        for i in range(len(arms)):
            for j in range(i + 1, len(arms)):
                d = compute_paired_discordant(records, arms[i], arms[j])
                lines.append(
                    f"| `{arms[i]}` vs `{arms[j]}` | {d['paired_tasks']} | "
                    f"{d['both_pass']} | {d['a_only']} | {d['b_only']} | {d['both_fail']} |"
                )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_dir", type=Path, help="Path to Harbor job output directory")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary")
    args = parser.parse_args()

    records = load_trial_records(args.job_dir)
    if not records:
        parser.error("no readable trial results")
    rows = summarize_by_arm(records)
    if args.as_json:
        print(json.dumps(rows, indent=2))
    else:
        print(format_markdown_report(records))
    if not any(r["scored_tasks"] > 0 for r in rows):
        import sys
        print("ERROR: zero valid scored trials across all arms.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
