"""Offline-first measurement commands, separate from scoring and repair."""
from pathlib import Path


def register(sub):
    from . import active, analysis, behavior, concepts, learning, paths, personal, search
    p = sub.add_parser("study", help="Design, measure and replay blinded writing experiments.")
    commands = p.add_subparsers(dest="study_command", required=True)
    for name, help_text in (
        ("corpus-build", "Extract source graphs, render links and isolated splits from four note indexes."),
        ("corpus-verify", "Audit original byte spans, split isolation and optional exact replay."),
        ("design", "Print 13 conditions, 24 pairs and a six-pair reader subset."),
        ("measure", "Measure Typst syntax and optional PDF geometry locally."),
        ("bind-visual", "Resolve reviewed links against local source and PDF bytes without compiling."),
        ("visual-compare", "Compare direct cues at the same reviewed mathematical sites in two renders."),
        ("compare", "Compare two anonymous excerpts in both orders."),
        ("repeat", "Run a blinded 13-passage design with matched repetitions."),
        ("reliability", "Analyze complete saved decisions offline."),
        *search.COMMANDS.items(),
        *learning.COMMANDS.items(),
        *concepts.COMMANDS.items(),
        *personal.COMMANDS.items(),
        ("reading-review", "Review stated mathematical links without asking a reader to complete tasks."),
        *paths.COMMANDS.items(),
        *active.COMMANDS.items(),
        *behavior.COMMANDS.items(),
        *analysis.COMMANDS.items(),
    ):
        cmd = commands.add_parser(name, help=help_text, allow_abbrev=False)
        cmd.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON (default).")
        cmd.add_argument("--output", type=Path, help="Create a new JSON file. Required for live calls.")
        if name in ("corpus-build","corpus-verify"):
            from . import corpus
            corpus.register(cmd,name)
        elif name=="reading-review":
            cmd.add_argument("--input",type=Path,required=True,help="Reviewed source passage or pair under study state.")
        elif name in active.COMMANDS:
            active.register(cmd,name)
        elif name in paths.COMMANDS:
            paths.register(cmd,name)
        elif name in behavior.COMMANDS:
            behavior.register(cmd,name)
        elif name in personal.COMMANDS:
            personal.register(cmd, name)
        elif name in concepts.COMMANDS:
            concepts.register(cmd, name)
        elif name in learning.COMMANDS:
            learning.register(cmd, name)
        elif name in search.COMMANDS:
            search.register(cmd, name)
        elif name in analysis.COMMANDS:
            analysis.register(cmd, name)
        elif name == "visual-compare":
            cmd.add_argument("--before",type=Path,required=True,help="Baseline measure JSON with operations.")
            cmd.add_argument("--after",type=Path,required=True,help="Same source rendered with new cues.")
        elif name == "bind-visual":
            cmd.add_argument("source",type=Path)
            cmd.add_argument("--pdf",type=Path,required=True)
            cmd.add_argument("--links",type=Path,required=True,help="Reviewed term and label selectors with optional operations.")
            cmd.add_argument("--markers",type=Path,help="Optional mannot marker bounds from a trusted build.")
            cmd.add_argument("--lines",help="One-based START:END, without splitting equations.")
        elif name == "measure":
            cmd.add_argument("source", type=Path)
            cmd.add_argument("--pdf", type=Path, help="Measure all pages of a separately supplied PDF.")
            cmd.add_argument("--visual", action="store_true",
                             help="Index PDF words for local visual search analysis. Requires --pdf.")
            cmd.add_argument("--visual-map", type=Path,
                             help="Measure reviewed source-to-PDF links. Implies --visual and --roles.")
            cmd.add_argument("--lines", help="One-based START:END, without splitting equations.")
            cmd.add_argument("--problem-anchor", help="Locate a unique literal phrase in prose or math.")
            cmd.add_argument("--writing", action="store_true", help="Report writing traits and local reader advice for formulas and referents.")
            cmd.add_argument("--steps", type=Path, help="Apply a source-bound intermediate-step rubric locally.")
            cmd.add_argument("--structure","--roles", action="store_true",
                             help="Trace step evidence and sentence purposes, reasons and spoken calculations.")
            cmd.add_argument("--relations", type=Path, help="Declare source-bound roles, bindings and dependencies.")
        elif name == "reliability":
            cmd.add_argument("reports", nargs="+", type=Path)
            cmd.add_argument("--threshold", type=float, default=.8)
        else:
            cmd.add_argument("--seed", type=int, default=20261223)
            if name == "design":
                cmd.add_argument("--slot", type=int, default=0, help="Zero-based topic rotation.")
                cmd.add_argument("--split", action="store_true", help="Vary the three notation traits with context held fixed.")
                continue
            if name == "compare":
                cmd.add_argument("files", nargs=2, type=Path, help="Plain UTF-8 excerpts, sent as supplied.")
            else:
                cmd.add_argument("bundle", type=Path, help="JSON array of 13 anonymous excerpts.")
            cmd.add_argument("--repeats", type=int, default=1 if name == "compare" else 3)
            mode = cmd.add_mutually_exclusive_group()
            mode.add_argument("--show-input", action="store_true", help="Preview the outgoing requests.")
            mode.add_argument("--live", action="store_true", help="Send reviewed packets. May incur charges.")
            mode.add_argument("--decision-file", type=Path, help="Replay the matching report offline.")
            cmd.add_argument("--expect-request-sha256", help="Required for live calls.")
            cmd.add_argument("--ledger", type=Path, help="Shared append-only budget reservations.")
            cmd.add_argument("--max-calls", type=int, help="Cumulative cap for this ledger.")
            cmd.add_argument("--cost-per-call-usd", help="User-supplied conservative bound per request.")
            cmd.add_argument("--max-cost-usd", help="Cumulative cap at the supplied per-call bound.")


def run(args, config):
    import json
    from .._publish import publish_file
    from . import active, analysis, behavior, concepts, design, experiment, learning, measure, metrics, paths, personal, search
    from .feedback import CHOICES
    from .files import decode, read
    if args.study_command in ("corpus-build","corpus-verify"):
        from . import corpus
        return corpus.command(args,config)
    if args.study_command=="reading-review":
        from . import reading
        return reading.command(args)
    if args.study_command in active.COMMANDS:
        return active.command(args)
    if args.study_command in paths.COMMANDS:
        return paths.command(args)
    if args.study_command in behavior.COMMANDS:
        return behavior.command(args)
    if args.study_command in personal.COMMANDS:
        return personal.command(args)
    if args.study_command in concepts.COMMANDS:
        from . import direct
        return direct.command(args, config)
    if args.study_command in learning.COMMANDS:
        return learning.command(args, config)
    if args.study_command in search.COMMANDS:
        result, summary = search.command(args, config)
        if not args.output:
            return summary
    elif args.study_command in analysis.COMMANDS:
        result = analysis.analyze(args,config)
    elif args.study_command=="visual-compare":
        from .visual_steps import compare
        result=compare(decode(read(args.before,32<<20)),decode(read(args.after,32<<20)))
    elif args.study_command=="bind-visual":
        from . import visual_search
        raw=read(args.source,1<<20)
        record=measure.measure(raw.decode(),Path(config.typst_lint_bin).resolve().parent,
                               args.lines,structure=True)
        pdf_bytes=read(args.pdf,64<<20)
        doc=measure.pdf_document(pdf_bytes)
        markers=decode(read(args.markers)) if args.markers else []
        result=visual_search.bind(raw,record,doc,decode(read(args.links)),markers,pdf_bytes=pdf_bytes)
    elif args.study_command == "design":
        result = {"status": "designed", **design.design(args.slot, args.seed),
                  "reader_choices": CHOICES, "call_count": 0}
        if args.split:
            from .writing import SPLIT, CONTEXT
            result.update(axes=list(SPLIT), fixed_axes=list(CONTEXT),
                          protocol="split_reader_v1", reader_only=True,
                          nominal_levels=[[(v+1)/2 for v in z] for z in result["points"]])
    elif args.study_command == "measure":
        syntax = Path(config.typst_lint_bin).resolve().parent
        steps = decode(read(args.steps)) if args.steps else None
        if args.steps and not isinstance(steps,dict):
            raise ValueError("Expected a derivation step rubric")
        relations = decode(read(args.relations)) if args.relations else None
        if args.relations and not isinstance(relations,dict):
            raise ValueError("Expected an argument relations object")
        raw = read(args.source, 1 << 20)
        visual = args.visual or args.visual_map is not None
        if visual and not args.pdf:
            raise ValueError("Visual search measurement requires --pdf")
        result = measure.measure(raw.decode(), syntax,
                                 args.lines, args.problem_anchor, writing=args.writing, steps=steps,
                                 structure=args.structure or visual, relations=relations)
        if visual:
            from . import visual_search
            pdf_bytes=read(args.pdf,64 << 20)
            doc=measure.pdf_document(pdf_bytes)
            spec = decode(read(args.visual_map)) if args.visual_map else None
            if args.visual_map and not isinstance(spec,dict):
                raise ValueError("Expected a visual link map")
            result["pdf"]=doc[0]
            result["visual_search"]=visual_search.inspect(raw,result,doc,spec,pdf_bytes=pdf_bytes)
        elif args.pdf:
            result["pdf"] = measure.pdf_features(args.pdf)
    elif args.study_command == "reliability":
        result = metrics.reliability([decode(read(path)) for path in args.reports], args.threshold)
    else:
        result = experiment.evaluate(args, config)
    if args.output:
        if not getattr(args, "live", False):
            dest = (
                Path(summary["output"])
                if args.study_command in search.COMMANDS and isinstance(summary, dict) and summary.get("output")
                else Path(args.output)
            )
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with publish_file(dest, encoding="utf-8") as stream:
                json.dump(result, stream, ensure_ascii=False, allow_nan=False, indent=2)
                stream.write("\n")
                if args.study_command in ("design-audit","design-update","structure-fit"):
                    if stream.tell() > analysis.DESIGN_FILE_LIMIT:
                        raise ValueError("Design file exceeds size limit. Reduce the study size")
        if args.study_command in search.COMMANDS:
            return summary
        if args.study_command=="bind-visual":
            result={"status":"bound","n_links":len(result["links"]),"call_count":0,
                    "source_sha256":result["source_sha256"],"pdf_sha256":result["pdf_sha256"]}
        if args.study_command == "profile":
            # Keep individual responses and per-fold predictions in the private file.
            result["held_out_relative"] = result["validation"]["relative"][result["primary"]]
            result["held_out_rejection"] = result["validation"]["rejection"]
            result["support"] = result["fit"]["support"]
        if args.study_command == "refine":
            result["held_out"] = result["validation"]["scores"]["v05"]
            result.pop("source")
        if args.study_command in ("structure-fit","design-update"):
            result["held_out"] = result["validation"]["scores"]["v06"]
        if args.study_command == "design-assess":
            result["scores"] = result["scores"]["v06"]
        if args.study_command=="design-audit":
            from .design_audit import order_report
            result["order_report"] = order_report(result["selected"])
        if args.study_command in ("design-audit","design-assess"):
            for key in ("before","after","if_all_relative"):
                if key in result:
                    result[key] = {k:result[key][k] for k in ("rows","rank","columns","nullity","condition_number")}
        if args.study_command=="visual-fit":
            result.pop("observations")
            result.pop("models")
        if args.study_command == "assess":
            result["scores"] = result["scores"]["v05"]
        result = {k: v for k, v in result.items() if k not in
                  ("packets", "requests", "results", "paragraphs", "passage_sha256", "structure","sentence_roles","visual_search","visual_cues",
                   "feedback", "irt", "hodge", "identifiability", "reliability",
                   "validation", "fit", "geometry", "prior_sensitivity", "step_sensitivity",
                   "quadratic_diagnostic", "observed_pair", "selected", "records", "observed",
                   "trace", "by_arm", "splits", "control_slots", "topic_order",
                   "training_matrix","candidates")}
        result["output"] = str(args.output)
    return result
