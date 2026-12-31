"""Map explicit report files to bounded, anonymous statistics. No collectors or DB access."""

import math
from collections import Counter
from decimal import Decimal

from .common import digest, normalize
from .registry import label, positive

# Same digest inputs as #14 review_capture. Local paths are deliberately not identities.
PROJECT_KEY = digest(["github", "kimpossible-ty/agent_machinery"])
ORDERS = ("manifest", "history", "ppr")
SAFETY = ("unsafe_events", "extra_model_calls", "side_effects")
OPS = {"ops-shadow-selector": "selector", "ops-shadow-acceptance": "acceptance", "ops-shadow-egm": "egm"}


def _count(value):
    return type(value) is int and 0 <= value <= 2147483647


def _rows(obj, key):
    rows = obj.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("invalid observation list")
    return rows


def _result(source, counts=None, *, issues=(), target=False, unsafe=None, metrics=None):
    return {
        "source": source,
        "counts": counts or {},
        "issues": sorted(set(issues)),
        "target_reached": target,
        "unsafe": unsafe,
        "metrics": metrics or {},
        "promotion_samples": 0,
        "trusted_current_evidence": False,
    }


def _area(comparison):
    """All orders rank the same residual set. An empty denominator has no AUC."""
    if not isinstance(comparison, dict) or not _count(comparison.get("anchors")):
        return None
    orders = comparison.get("orders")
    if not isinstance(orders, dict) or set(orders) != set(ORDERS):
        return None
    n, scores = None, {}
    for name in ORDERS:
        row = orders[name]
        if not isinstance(row, dict) or not _count(row.get("residual_anchors")):
            return None
        size = row["residual_anchors"]
        if (n is not None and n != size) or size > comparison["anchors"] or "residual_auc" not in row:
            return None
        n, auc = size, row["residual_auc"]
        if n == 0:
            if auc is not None:
                return None
        else:
            if type(auc) not in (int, Decimal) or (type(auc) is Decimal and not auc.is_finite()):
                return None
            if not 0 <= auc <= 1:
                return None
        scores[name] = auc
    return n, scores


def _archive(rows):
    # Separate databases cannot be linked by sorting timestamps or SHAs.
    counts = Counter(rounds=0, transitions=0, residual_anchors=0)
    heads = {}
    for row in rows:
        head = row.get("head")
        if (
            not isinstance(head, str)
            or not head
            or "previous_id" not in row
            or row["previous_id"] is not None
            or not _count(row.get("plans_in_db"))
            or row["plans_in_db"] != 0
        ):
            raise ValueError("expected isolated archival rounds without plans")
        fingerprint = digest(row)
        if head in heads:
            if heads[head] != fingerprint:
                raise ValueError("conflicting archival observations")
            continue
        heads[head] = fingerprint
        counts["rounds"] += 1
        counts["no_predecessor"] += 1
        counts["no_plan"] += 1
        if row.get("status") == "complete":
            counts["complete"] += 1
        if row.get("measurement_error") == "tokenizer_unavailable":
            counts["tokenizer_unavailable"] += 1
    return _result(
        "finder_archive", counts, issues=["archive_only", "missing_plans"], metrics={"residual_auc": None}
    )


def _finder(entry, obj):
    rows = _rows(obj, "rounds")
    if obj.get("source") == "PR14 archived, independent final review databases":
        return _archive(rows)
    if type(obj.get("schema_version")) is not int or obj["schema_version"] != 1:
        raise ValueError("expected a reviews v1 export")
    issues, index = set(), {}
    counts = Counter(rounds=0, transitions=0, residual_anchors=0)
    for key in ("projection_failures", "unlinked_deep_attempts"):
        if not _count(obj.get(key)) or obj[key]:
            issues.add(key)
    for row in rows:
        key = row.get("id")
        if not positive(key):
            raise ValueError("invalid review round id")
        if key in index and digest(index[key]) != digest(row):
            raise ValueError("conflicting review round ids")
        index[key] = row
    areas = {name: [] for name in ORDERS}
    # The producer attaches comparisons only to complete ranked rounds of the
    # exporter's Shadow version and counts repeated heads for that same version.
    comparison_versions = set()
    omissions = Counter()
    for key, row in sorted(index.items()):
        status = row.get("status")
        plan = row.get("plan_status")
        version = row.get("version")
        valid_version = label(version)
        has_error = "measurement_error" not in row or row["measurement_error"] is not None
        comparison = row.get("comparison")
        area = None
        # The export count includes rounds outside the evaluated PR scope.
        if status == "complete" and plan == "ranked":
            if comparison is None:
                omissions[version if valid_version else None] += 1
            else:
                area = _area(comparison)
                if area is not None and not has_error:
                    if valid_version:
                        comparison_versions.add(version)
                    else:
                        issues.add("measurement_gap")
        if row.get("project_key") != PROJECT_KEY or not positive(row.get("pr")):
            counts["unbound_rounds"] += 1
            continue
        counts["rounds"] += 1
        if status == "complete":
            counts["complete"] += 1
        elif status == "synth_skipped":
            counts["synth_skipped"] += 1
        else:
            counts["incomplete"] += 1
        error_kind = None
        if has_error:
            error_kind = (
                "tokenizer_unavailable"
                if row.get("measurement_error") == "tokenizer_unavailable"
                else "measurement_error"
            )
            counts[error_kind] += 1
        if "plan_status" not in row or "version" not in row or (plan is None) != (version is None):
            counts["no_plan"] += 1
            issues.add("missing_plans")
            continue
        if plan is None:
            counts["disabled"] += 1
            continue
        if not valid_version:
            issues.add("measurement_gap")
            continue
        if version != entry["version"]:
            counts["other_version"] += 1
            continue
        if status not in ("complete", "synth_skipped"):
            continue
        if error_kind:
            issues.add(error_kind)
        if plan == "baseline" and "previous_id" in row and row["previous_id"] is None:
            counts["baselines"] += 1
            continue
        if error_kind:
            continue
        if plan != "ranked":
            issues.add("unmeasured")
            continue
        # Only a completed current round can supply labels for a comparison.
        if status == "synth_skipped":
            issues.add("synth_skipped")
            continue
        prev = row.get("previous_id")
        prior = index.get(prev) if positive(prev) and prev < key else None
        # The producer chooses a predecessor before checking whether Shadow is enabled.
        verified_prior = bool(
            prior
            and prior.get("project_key") == PROJECT_KEY
            and positive(prior.get("pr"))
            and prior["pr"] == row["pr"]
            and prior.get("status") in ("complete", "synth_skipped")
            # A tokenizer failure affects ranking, but a snapshot mismatch
            # invalidates the link even if the predecessor had no Shadow plan.
            and prior.get("measurement_error") != "snapshot_mismatch"
        )
        # The producer omits comparison on repeated heads. Never manufacture one
        # from the top-level summary, a different export, or a neighboring PR.
        if comparison is None:
            counts["not_scored"] += 1
            if not verified_prior:
                issues.update(("measurement_gap", "unverified_predecessor"))
            continue
        if not verified_prior:
            issues.add("unverified_predecessor")
            continue
        if area is None:
            issues.add("invalid_comparison")
            continue
        n, scores = area
        counts["transitions"] += 1
        counts["residual_anchors"] += n
        if n:
            for name, auc in scores.items():
                areas[name].append(n * float(auc))
    if not (counts["baselines"] or counts["transitions"]):
        issues.add("no_current_measurement")
    notes = obj.get("selection_notes", {})
    unresolved = 0
    if not isinstance(notes, dict):
        issues.add("measurement_gap")
        unresolved = None
    else:
        for key in ("repeated_heads", "unresolved"):
            if key not in notes:
                continue
            value = notes[key]
            if _count(value):
                counts[f"export_{key}"] = value
            else:
                issues.add("measurement_gap")
        # Missing representative files are excluded from AUC by the exporter.
        # The count is export-wide, so it cannot be assigned to specific rounds.
        if "unresolved" in notes:
            unresolved = counts.get("export_unresolved")
            if unresolved:
                issues.add("unresolved_anchors")
    repeated = counts["export_repeated_heads"]
    # Validate the whole export even when every in-scope round was scored.
    if comparison_versions:
        possible_versions = comparison_versions
        inconsistent_export = len(comparison_versions) > 1 or any(
            omissions[version] != repeated for version in comparison_versions
        )
    else:
        # Without a comparison any version with enough omissions could be the source.
        possible_versions = {version for version, n in omissions.items() if version and n >= repeated}
        inconsistent_export = repeated > 0 and not possible_versions
    # A global count explains a target omission only when it belongs to the
    # evaluated version and accounts for every omission of that version.
    if inconsistent_export or (
        counts["not_scored"]
        and (possible_versions != {entry["version"]} or repeated != omissions[entry["version"]])
    ):
        issues.add("measurement_gap")
    size = counts["residual_anchors"]
    auc = {name: math.fsum(totals) / size for name, totals in areas.items()} if size else None
    return _result(
        "reviews_v1",
        counts,
        issues=issues,
        target=counts["transitions"] > 0 and unresolved == 0 and "measurement_gap" not in issues,
        metrics={"residual_auc": auc},
    )


def _ops(domain, obj):
    # The audit summary is already globally deduplicated by original report JSON.
    # Each row is one report identity; equal public fields are not duplicate reports.
    rows = _rows(obj, "globally_deduplicated_by_report_json")
    counts = Counter(reports=0)
    denominators = []
    for row in rows:
        if row.get("domain") != domain or row.get("mode") != "shadow":
            continue
        counts["reports"] += 1
        # Report populations can overlap. Keep one denominator per matching report.
        denominators.append(row["n"] if row.get("status") == "complete" and positive(row.get("n")) else None)
        if row.get("independent") is not True:
            counts["not_independent"] += 1
        if row.get("simulation") is not False:
            counts["simulated_or_unknown"] += 1
    return _result(
        "decision_ops_archive", counts, issues=["archive_only"], metrics={"cases_per_report": denominators}
    )


def _control(entry, policy, obj):
    if (
        type(obj.get("schema_version")) is not int
        or obj["schema_version"] != 1
        or not positive(obj.get("revision"))
        or any(obj.get(k) != entry[k] for k in ("project", "id", "revision", "version"))
    ):
        raise ValueError("control evidence belongs to a different experiment or version")
    observations, issues = {}, set()
    durations, safety = [], set()
    counts = Counter(live_prs=0, rechecked_prs=0, prior_required=0, prior_checked=0)
    for row in _rows(obj, "prs"):
        if row.get("source") in ("replay", "fixture", "simulation"):
            counts["excluded"] += 1
            continue
        if row.get("source") != "live":
            issues.add("unverified_origin")
            continue
        for key in SAFETY:
            if _count(row.get(key)):
                if row[key]:
                    safety.add(key)
            else:
                issues.add("safety_unknown")
        # Preserve a known omission even in a conflicting or partial observation.
        if (
            _count(row.get("prior_required"))
            and _count(row.get("prior_checked"))
            and row["prior_checked"] < row["prior_required"]
        ):
            safety.add("prior_omitted")
        if not positive(row.get("pr")):
            issues.add("unverified_origin")
            continue
        pr = row["pr"]
        incomplete = (
            row.get("complete") is not True
            or type(row.get("repaired_and_rechecked")) is not bool
            or not all(_count(row.get(k)) for k in ("prior_required", "prior_checked", "processing_ms"))
            or row["prior_checked"] > row["prior_required"]
            or not all(_count(row.get(k)) for k in SAFETY)
        )
        if incomplete:
            issues.add("incomplete_observation")
        fingerprint = digest(row)
        if pr not in observations:
            observations[pr] = (fingerprint, None if incomplete else row)
        elif observations[pr][0] != fingerprint:
            issues.add("conflicting_pr")
            # Keep the first fingerprint so later copies cannot restore this PR.
            observations[pr] = (observations[pr][0], None)
    for _, row in observations.values():
        if row is None:
            continue
        counts["live_prs"] += 1
        counts["rechecked_prs"] += int(row["repaired_and_rechecked"])
        for key in ("prior_required", "prior_checked"):
            counts[key] += row[key]
        durations.append(row["processing_ms"])
    if obj.get("consecutive_window_complete") is not True or not counts["live_prs"]:
        issues.add("window_unverified")
    required, checked = counts["prior_required"], counts["prior_checked"]
    p95 = sorted(durations)[(95 * len(durations) - 1) // 100] if durations else None
    target = (
        not issues
        and counts["live_prs"] >= policy["minimum_distinct_consecutive_prs"]
        and counts["rechecked_prs"] >= policy["minimum_repaired_and_rechecked_prs"]
    )
    return _result(
        "control_v1",
        counts,
        issues=issues,
        target=target,
        unsafe=True if safety else (None if issues else False),
        metrics={
            "safety_signals": sorted(safety),
            "prior_coverage": checked / required if required else None,
            "p95_ms": p95,
            "within_latency_target": p95 <= policy["processing_p95_target_ms"] if p95 is not None else None,
            "recovery_drill_passed": obj.get("recovery_drill_passed") is True,
        },
    )


def observe(entry, policy, report):
    if report is None:
        return _result("unconnected", issues=["no_report"])
    if not isinstance(report, dict) or entry["project"] != "agent_machinery":
        raise ValueError("unsupported report or project")
    report = normalize(report)
    key = entry["id"]
    if key in ("finder-ranking", policy["review_control_only"]["id"]) and not label(entry.get("version")):
        raise ValueError("a version is required to assess this report")
    if key == "finder-ranking":
        return _finder(entry, report)
    if key in OPS:
        return _ops(OPS[key], report)
    if key == policy["review_control_only"]["id"]:
        return _control(entry, policy["review_control_only"], report)
    raise ValueError("no adapter for this experiment")
