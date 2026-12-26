"""Offline study diagnostics for the v0.10 corpus and reviewed v0.9 PDFs."""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path

from ... import __version__
from .. import corpus
from ..corpus.splits import SPLITS
from ..corpus.syntax import local_file
from ..._storage import require
from ..corpus.verify import verify
from ..files import decode, digest, read
from . import masked, rendered, source
from .metrics import distribution

COMMANDS = {
    "search-audit": "Measure source search variables and training design on a verified corpus.",
    "search-compare": "Compare task-specific ink, geometry and candidate information in two reviewed renders.",
}


def register(cmd, name):
    if name == "search-audit":
        cmd.add_argument("--root", type=Path, required=True, help="Read-only source root for integrity checks.")
        cmd.add_argument("--dataset", type=Path, required=True, help="A v0.10 corpus directory.")
        cmd.add_argument("--lineage", type=Path, help="Use the exact lineage declared at extraction.")
        cmd.add_argument("--renderings", type=Path, help="Use the original rendering manifest, if any.")
    else:
        cmd.add_argument("--before", type=Path, required=True, help="Original study measure JSON.")
        cmd.add_argument("--after", type=Path, required=True, help="Matched study measure JSON.")


def stamp(result):
    here = Path(__file__).resolve().parent
    code = sorted(here.glob("*.py")) + [here.parent / k for k in
        ("numeric.py", "visual_steps.py", "visual_search.py", "files.py")]
    data = {**result, "runner": __version__, "code_sha256": digest([(p.name, digest(read(p))) for p in code])}
    return {**data, "fingerprint": digest(data)}


def audit(root, syntax, path, *, lineage=None, renderings=None):
    checked = verify(root, syntax, path, lineage=lineage, renderings=renderings)
    index = decode(local_file(path, "index.json"))
    require(checked["fingerprint"] == index["fingerprint"] == digest(
        {k: v for k, v in index.items() if k != "fingerprint"}), "Corpus changed during analysis")

    def load(name):
        raw = local_file(path, name, 128 << 20)
        require(digest(raw) == index["artifacts"][name], "Artifact changed during analysis")
        return decode(raw)

    splits = load("splits.json")
    quality = load("quality.json")
    units = {u["equation"]: u for u in splits["units"]}
    active, folds, ranks = set(), {}, {}
    for fold in SPLITS:
        items = load(f"masked/{fold}.json")
        keys = load(f"keys/{fold}.json")
        active.update(k["annotation"] for k in keys)
        # The integrity pass verifies every key. The held-out slots never enter scoring.
        folds[fold], ranks[fold] = masked.assess(items, None if fold == "test" else keys)
    refs = defaultdict(list)
    for ref in load("references.json"):
        if ref["kind"] == "reference":
            refs[ref["node"].split(":")[0]].append(ref)
    records = {k: [] for k in ("displays", "pairs", "operations", "references")}
    measured, themes = [], Counter()
    for entry in load("manifest.json")["files"]:
        if entry["status"] != "processed":
            continue
        fid = entry["id"]
        doc = load(f"graphs/{fid}.json")
        row = source.inspect_graph(doc, units, refs[fid], active)
        for name in records:
            records[name].extend(row[name])
        for theme, view in load(f"views/{fid}.json")["themes"].items():
            themes[view["reason"] or view["status"]] += 1
            if view["status"] == "measured":
                measured.append({"file": fid, "declared_theme": theme, **rendered.describe(view["v09"])})
    require(len(records["displays"]) == checked["displays"] and len(records["pairs"]) == checked["pairs"]
            and {r["annotation"] for r in records["pairs"] if r["masked_example"]} == active,
            "Inconsistent graph and masked query inventory")
    return stamp({
        "format": "math-search-source-v1", "status": "analyzed" if checked["status"] == "verified" else "partial",
        **rendered.META, "corpus": checked, "supervision": "source_evidence_only",
        "source": source.summarize(records), "masked": folds,
        "withheld": {"single_candidate": quality["totals"].get("single_candidate_pairs", 0),
                     "unusable": quality["totals"].get("masked_unusable_pairs", 0),
                     "other": quality["withheld_rows"]},
        "pdf": {"themes": dict(themes), "linked_views": len(measured),
                "notes": sum(len(v["notes"]) for v in measured), "tasks": sum(len(v["groups"]) for v in measured)},
        "records": {**records, "measured": measured, "masked_evaluation": ranks},
    })


def _render_summary(side):
    groups = side["groups"]
    return {
        "target_misses": sum(len(g["missing_targets"]) for g in groups),
        "origin_misses": sum(len(g["missing_origins"]) for g in groups),
        "extra_targets": sum(g["extra"] for g in groups),
        "remaining": distribution(g["remaining"] for g in groups),
        "local_reduction_bits": distribution(g["local_reduction_bits"] for g in groups),
        "nearest_rival_gap_pt": distribution(c["nearest_gap_pt"] for g in groups for c in g["crowding"]),
        "note_gap_pt": distribution(note["edge_gap_pt"] for note in side["notes"]),
        "cross_page_notes": sum(note["status"] == "different_pages" for note in side["notes"]),
    }


def command(args, config):
    output = corpus._directory(args.output) if args.output else None
    if output is not None:
        require(not output.exists() and not output.is_symlink(), "Use a new output. Earlier evidence is immutable")
    try:
        if args.study_command == "search-audit":
            result = audit(args.root, Path(config.typst_lint_bin).resolve().parent,
                           corpus._directory(args.dataset), lineage=args.lineage, renderings=args.renderings)
            s = result["source"]
            counts = {"corpus_fingerprint": result["corpus"]["fingerprint"], "displays": s["displays"],
                      "pairs": s["direct_pairs"], "pdf": result["pdf"],
                      "folds": {k: v["examples"] for k, v in result["masked"].items()},
                      "rank": {k: v["rank"] for k, v in s["training_design"].items() if isinstance(v, dict)},
                      "min_rank_without_one_topic": {k: v["block_deletion"]["topic"]["min_rank_after_deletion"]
                          for k, v in s["training_design"].items() if isinstance(v, dict) and "block_deletion" in v}}
        else:
            result = stamp(rendered.compare(*(decode(read(p, 32 << 20)) for p in (args.before, args.after))))
            counts = {"groups": len(result["after"]["groups"]), "notes": len(result["after"]["notes"]),
                      "matching_scope": result["matching_scope"],
                      "original": _render_summary(result["before"]), "variant": _render_summary(result["after"])}
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        raise ValueError("Check search inputs and saved evidence") from exc
    summary = {**rendered.META, **{k: result[k] for k in ("format", "status", "fingerprint")}, **counts}
    if output:
        # The common writer is create-only and uses 0600. Keep all occurrence IDs off stdout.
        return result, {**summary, "output": str(output)}
    return result, summary
