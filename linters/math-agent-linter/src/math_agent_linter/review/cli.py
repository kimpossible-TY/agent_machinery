"""Review-only CLI, shared with the math-runner passthrough."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from .engine import MAX_CALLS, OFFLINE_MODELS, ReviewError
from .impact import impact
from .pairs import calibrate_style, compare
from .reading import read_passages


def add_review_parser(subparsers):
    root = subparsers.add_parser("review", help="Preview or request advisory manuscript decisions.",
                                 description="Read-only math review. Preview is offline. Only --live uses Gemini.",
                                 allow_abbrev=False)
    commands = root.add_subparsers(dest="review_command", required=True)

    def command(name, help_text, fn):
        parser = commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        parser.set_defaults(review_function=fn)
        mode = parser.add_mutually_exclusive_group()
        parser.add_argument("--preview-model", choices=OFFLINE_MODELS,
                          help="Reconstruct an archived request offline without calling the model.")
        mode.add_argument("--live", action="store_true", help="Send the selected excerpts to Gemini. May incur costs.")
        mode.add_argument("--decision-file", type=Path, help="Replay answers bound to the preview digest offline.")
        mode.add_argument("--show-input", action="store_true", help="Include exact outbound packets in local preview.")
        parser.add_argument("--expect-request-sha256", help="Reject input that differs from this preview digest.")
        parser.add_argument("--max-calls", type=int, default=MAX_CALLS, help="Live request cap from 1 to 20.")
        cache = parser.add_mutually_exclusive_group()
        cache.add_argument("--no-cache", action="store_true", help="Skip both cache reads and writes.")
        cache.add_argument("--cache-dir", type=Path)
        parser.add_argument("--json", action="store_true", help="Print the full structured report.")
        return parser

    pair = command("compare", "Compare proof strategy, personal style and editing regressions.", compare)
    pair.add_argument("before", type=Path)
    pair.add_argument("after", type=Path)
    pair.add_argument("--before-lines", metavar="START:END")
    pair.add_argument("--lines", metavar="START:END", help="Line range in the revised file.")
    pair.add_argument("--check", dest="checks", action="append", choices=("strategy", "style", "regression"))
    pair.add_argument("--profile", type=Path, help="Optional JSON array of editorial priorities.")
    pair.add_argument("--seed", type=int, help="Reproducible randomization of the blind comparison.")

    reader = command("read", "Check prerequisites and whether a reader can anticipate the next tool.", read_passages)
    reader.add_argument("path", type=Path)
    selector = reader.add_mutually_exclusive_group()
    selector.add_argument("--lines", metavar="START:END", help="Read this exact range as a single passage.")
    selector.add_argument("--subsection", help="Review every prose paragraph in this subsection, by page.")
    reader.add_argument("--check", dest="checks", action="append", choices=("prerequisites", "anticipation"))
    reader.add_argument("--prior", type=Path, action="append", default=[], help="Earlier Typst file. Repeatable.")
    reader.add_argument("--glossary", type=Path, help="Short plain-text list of assumed background.")
    reader.add_argument("--offset", type=int, default=0)
    reader.add_argument("--limit", type=int, default=10, help="Passages per page, at most 10.")

    wiki = command("impact", "Trace changed theorem statements to proof applications.", impact)
    wiki.add_argument("--repo-root", dest="root", type=Path, required=True)
    wiki.add_argument("--baseline", type=Path, help="Earlier cards JSON. Defaults to rules/math-wiki.json.")
    wiki.add_argument("--label", dest="labels", action="append", default=[], help="Baseline theorem. Repeatable.")
    wiki.add_argument("--include-aliases", action="store_true", help="Also inspect unlinked names from the cards.")
    wiki.add_argument("--offset", type=int, default=0)
    wiki.add_argument("--limit", type=int, default=20, help="Direct matches per page, at most 20.")

    replay = command("calibrate-style", "Replay eligible pairs from the 25 historical editorial cases.", calibrate_style)
    replay.add_argument("--cases", dest="path", required=True, type=Path, help="Local 2026-12-12 cases.json.")
    replay.add_argument("--seed", type=int)


def _decision(item):
    if item.get("choice") != "uncertain":
        return item["choice"]
    if "orientations" in item:
        votes = item["orientations"]
        return f"uncertain (both {votes[0]['mapped']}, min {min(v['confidence'] for v in votes):.3f})"
    return f"uncertain ({item['raw_choice']}, {item['confidence']:.3f})"


def _human(report):
    yield (f"{report['review']}  {report['status']}  advisory only  "
           f"{report['call_count']} calls / {report['request_count']} planned  "
           f"{report['question_count']} questions  {report['cache_hits']} cache hits")
    yield f"Request SHA256  {report['request_sha256']}"
    for key in ("reason", "error_type", "seed"):
        if key in report:
            yield f"{key}  {report[key]}"
    for axis in ("strategy", "style"):
        if axis in report:
            yield f"{axis}  {_decision(report[axis])}"
    for axis, result in report.get("regression", {}).items():
        yield f"regression  {axis}  {_decision(result)}"
    if "text_changes" in report:
        for side, changes in report["text_changes"].items():
            for loc in changes["locations"]:
                yield f"  {side} {loc['kind']} {loc.get('operator', '')}  line {loc['line']} col {loc['column']}"
    for row in report.get("passages", []):
        span = "-".join(map(str, row["lines"]))
        fields = [f"lines {span}"]
        if "prerequisites" in row:
            fields.append(f"prerequisites {_decision(row['prerequisites'])}")
        if "anticipation" in row:
            fields.append(f"anticipation {row['anticipation']}  before {_decision(row['before'])}  "
                          f"bridge {_decision(row['bridge'])}")
        yield "  ".join(fields)
        for ref in row["forward_references"]:
            yield f"  @{ref['label']}  line {ref['use_line']} -> {ref['definition_line']}"
    for item in report.get("changes", []):
        result = item["problem"] or _decision(item.get("change", {"choice": "not_evaluated"}))
        yield (f"{item['label']}  {result}  {item['direct_count']} direct candidates  "
               f"{len(item['indirect'])} indirect references")
        for site in item["uses"] + item.get("unresolved_uses", []):
            outcome = _decision(site) if "choice" in site else "unresolved"
            yield f"  {site['source']}:{site['line']}  {outcome}  {site['match']}"
        for site in item["indirect"]:
            yield f"  {site['source']}:{site['line']}  via {' -> '.join(site['via'])}"
    for row in report.get("pairs", []):
        yield f"case {row['case_id']}  {_decision(row)}"
    if "metrics" in report:
        yield json.dumps(report["metrics"], ensure_ascii=False)
    scope = report.get("scope", {})
    if scope.get("next_offset") is not None:
        yield f"More candidates available  --offset {scope['next_offset']}"
    if report["status"] == "preview":
        yield "No model called. Inspect with --show-input or explicitly select --live."


def run_review(args):
    params = vars(args).copy()
    as_json = params.pop("json") or params["show_input"]
    params.pop("command")
    params.pop("review_command")
    fn = params.pop("review_function")
    try:
        if params["preview_model"] is not None and (params["live"] or params["decision_file"] is not None):
            raise ReviewError("Model overrides are only available for offline previews")
        report = fn(**params)
    except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError, OverflowError) as exc:
        message = str(exc) if isinstance(exc, ReviewError) else f"Invalid review input ({type(exc).__name__})"
        if as_json:
            print(json.dumps({"schema_version": 1, "status": "error", "error": message, "advisory_only": True}))
        else:
            print(message, file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print("\n".join(_human(report)))
    return 2 if report["status"] == "incomplete" else 0
