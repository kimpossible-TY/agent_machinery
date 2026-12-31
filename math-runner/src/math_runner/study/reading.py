"""Source-side review without reader tasks, timings, preference estimates or automatic cuts."""
from __future__ import annotations

from pathlib import Path

from . import behavior, corpus
from .behavior import relations
from .._storage import require
from .files import digest, read
from .._publish import json_bytes, publish_bytes

SINGLE = "math-reading-passage-v1"
FORMAT = "math-reading-review-v1"
QUANTITATIVE = {"representation","equality","equivalence"}


def _window(sets, goals):
    """Shortest consecutive reviewed source window covering the requested links. Earliest on ties."""
    candidates = []
    for start in range(len(sets)):
        seen = set()
        for end in range(start,len(sets)):
            seen.update(sets[end])
            if seen>=goals:
                candidates.append((end-start+1,start,end))
                break
    if not candidates:
        return None
    size,start,end = min(candidates)
    return {"first_line":start,"last_line":end,"span_lines":size,
            "lines_without_goal_evidence":[i for i in range(start,end+1) if not goals & sets[i]]}


def _passage(rows,source,goals,facts):
    by_line = [set() for _ in rows]
    for span in source["reviewed_occurrences"]:
        by_line[span["line"]].add(span["id"])
    channels = {"math":set(),"prose":set()}
    records = []
    for i,(row,ids) in enumerate(zip(rows,by_line,strict=True)):
        kind = row["kind"]
        prev = channels["math"] | channels["prose"]
        known = row["claims"] is not None
        # The first equation for a relation previously expressed only in words can aid reading.
        rec = {"line":i,"source_sha256":row["source_sha256"],"channel":kind,"reviewed":known,
               "relations":sorted(ids) if known else None,
               "first_witnesses":sorted(ids-prev) if known else None,
               "first_formula_after_prose":sorted((ids-channels["math"]) & channels["prose"])
                   if known and kind=="math" else None,
               "all_annotated_math_repeated":bool(ids and ids<=channels["math"]) if known and kind=="math" else None}
        records.append(rec)
        channels[kind].update(ids)
    complete = not source["unreviewed"]
    unseen = goals-set(source["covered"])
    only_words = (goals & channels["prose"])-channels["math"]
    repeated = [r["line"] for r in records if r["all_annotated_math_repeated"]]
    hints = []
    def suggest(key,target):
        if target:
            hints.append({"action":key,"evidence":target})

    if complete:
        suggest("check_missing_goal_before_adding_prose",sorted(unseen))
        suggest("consider_showing_the_relation_as_math",
                sorted(k for k in only_words if facts[k][0] in QUANTITATIVE))
    else:
        suggest("review_unannotated_lines_first",source["unreviewed"])
    suggest("check_if_restatement_also_serves_another_role",repeated)
    span = _window(by_line,goals) if complete else None
    if span:
        suggest("check_intervening_lines_before_grouping_relations",span["lines_without_goal_evidence"])
    return {"source":source, "line_evidence":records, "covered":source["covered"],
            "not_explicit":sorted(unseen) if complete else None,
            "unresolved":sorted(unseen) if not complete else [],
            "goals_only_in_prose":sorted(only_words) if complete else None,
            "math_restatement_candidates":repeated,
            "goal_window":span,
            "formula_window":_window([v if r["kind"]=="math" else set() for r,v in zip(rows,by_line,strict=True)],
                                     goals) if complete else None,
            "suggestions":hints}


def review(data):
    """Reuse the same checked fact vocabulary, UTF-8 witnesses and task definition as the pilot."""
    require(isinstance(data,dict),"Expected a reviewed passage or pair")
    single = data.get("format")==SINGLE
    if single:
        require(set(data)=={"format","id","task","facts","goals","given","rows"},
                "Use the single-passage schema")
        pair = {k:v for k,v in data.items() if k!="rows"}
        pair.update(format=relations.FORMAT,a=data["rows"],b=data["rows"])
    else:
        pair = data
    audit = relations.compare(pair)
    goals = set(audit["goals"])
    sides = {"passage":"a"} if single else {"a":"a","b":"b"}
    passages = {name:_passage(pair[k],audit[k],goals,audit["facts"]) for name,k in sides.items()}
    return {"format":FORMAT,"input_sha256":digest(data),"task":audit["task"],"id":audit["id"],
            "facts":audit["facts"],"goals":audit["goals"],"given":audit["given"],
            "complete_review":audit["complete_review"],"passages":passages,
            "change":None if single else audit["change"],
            "basis":"reviewed_source_only","reviewer_sha256":digest([digest(read(Path(__file__))),
                       digest(read(Path(relations.__file__)))]),
            "questions_presented":0,"response_collection":False,"effort_measured":False,
            "preference_inferred":False,"truth_verified":False,"authoring_changed":False,
            "gate_changed":False,"training_updates":0,"call_count":0,"advisory_only":True}


def command(args):
    require(bool(args.output),"Provide a fresh --output under study state")
    target = corpus._directory(args.output)
    require(not target.exists() and not target.is_symlink(),"Use a fresh --output")
    try:
        result = review(behavior.load(args.input))
        signature = digest(result)
    except (TypeError,KeyError,RecursionError,OverflowError,UnicodeError) as e:
        raise ValueError("Malformed source review") from e
    target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    publish_bytes(target,json_bytes({**result,"fingerprint":signature}))
    return {"status":"reviewed","fingerprint":signature,"complete_review":result["complete_review"],
            "passages":len(result["passages"]),"questions_presented":0,"call_count":0,
            "advisory_only":True}
