"""Relative preferences for controlled one-equation contrasts only."""
from __future__ import annotations

from . import bayes, events, structure_model as sm
from .event_scores import winner
from .files import digest
from .numeric import spectrum
from .sentence_roles import NAMES, ROLE_POLICY, _declarations
from .writing import CONTEXT, sha

FORMAT = "math-reader-roles-profile-v1"
ARMS = ("bare",*NAMES)


def vector(a,b):
    if a not in ARMS or b not in ARMS or a==b:
        raise ValueError("Expected two distinct controlled roles")
    return [float(a==s)-float(b==s) for s in NAMES]


def reviewed(entry):
    """Require an isolated full sentence, its declaration and the same displayed step."""
    point=sm.point(entry)
    graph=entry["structure"]
    roles=entry.get("sentence_roles")
    record=entry["writing"]
    if (not isinstance(roles,dict) or roles.get("format")!=ROLE_POLICY
            or roles.get("roles_sha256")!=digest({k:v for k,v in roles.items() if k!="roles_sha256"})
            or any(roles.get(k)!=graph[k] for k in ("graph_sha256","passage_sha256","source_sha256"))
            or not sha(roles.get("context_sha256")) or not isinstance(roles.get("sentences"),list)):
        raise ValueError("Use the sentence roles bound to the original measurement")
    equations=[(i,n) for i,n in enumerate(graph["nodes"]) if n["kind"]=="equation"]
    sentences=[(i,n) for i,n in enumerate(graph["nodes"]) if n["kind"]=="sentence"]
    if (len(equations)!=1 or not equations[0][1]["display"] or len(record["steps"])!=1 or
            len(sentences)>1 or len(sentences)!=len(roles["sentences"])):
        raise ValueError("Role calibration requires a single display and at most one sentence")
    step=record["steps"][0]
    index,eq=equations[0]
    anchor=eq["evidence"]
    if (not step["formula"] or not sha(anchor.get("sha256")) or
            any(anchor[k]!=step["formula"][k] for k in ("start","end","sha256"))):
        raise ValueError("Use the entire display, including its delimiters, as the single step")
    arm,position="bare",None
    if sentences:
        i,s=sentences[0]
        row=roles["sentences"][0]
        claims=_declarations(graph).get(i,[])
        if (not isinstance(row,dict) or row.get("basis")!="declared" or row.get("sentence")!=i
                or row.get("evidence")!=s["evidence"] or len(claims)!=1 or claims!=row.get("reviewed_links")
                or not claims[0]["compatible"] or row.get("roles")!=[claims[0]["role"]]
                or claims[0]["step"]!=step["id"] or claims[0]["target"]!=index
                or graph["nodes"][claims[0]["node"]]["evidence"]!=s["evidence"]):
            raise ValueError("Declare one reviewed role spanning the full sentence and bound to this step")
        arm=claims[0]["role"]
        loc=s["evidence"]
        position=("before" if loc["end"]<=anchor["start"] else
                  "after" if anchor["end"]<=loc["start"] else None)
        if position is None or position!=claims[0]["order"]:
            raise ValueError("Check the position of the reviewed sentence")
    if ((arm=="narration")!=bool(step["verbal"])
            or step["verbal"] and step["verbal"]["sha256"]!=sentences[0][1]["evidence"]["sha256"]
            or not sentences and record["prose_chars"]):
        raise ValueError("Count only the complete verbal readout as a repeated calculation")
    return {"arm":arm,"position":position,"equation":anchor["sha256"],
            "context":roles["context_sha256"],"passage":point["passage"],
            "context_scores":[record["scores"][k] for k in CONTEXT],
            "rubric":point["rubric"],"roles_sha256":roles["roles_sha256"]}


def match(left,right):
    a,b=reviewed(left),reviewed(right)
    if (any(a[k]!=b[k] for k in ("equation","context","context_scores","rubric")) or
            a["position"] and b["position"] and a["position"]!=b["position"]):
        raise ValueError("Match the task, context, formula and sentence position on both sides")
    return a,b,vector(a["arm"],b["arm"])


def distribution(model,z):
    return bayes.relative(model,z)["probabilities"]


def load_fit(profile):
    if (not isinstance(profile,dict) or profile.get("format")!=FORMAT
            or not isinstance(profile.get("fit"),dict) or profile.get("fit_sha256")!=digest(profile["fit"])):
        raise ValueError("Use an intact role profile")
    f=profile["fit"]
    events._moments(f.get("direction"),"relative",NAMES,False)
    if (not all(sha(f.get(k)) for k in ("plan_sha256","answers_sha256","pool_sha256","base_sha256",
                                        "assessment_sha256","precommitted_sha256"))
            or not isinstance(f.get("observations"),list) or not 1<=len(f["observations"])<=6
            or not isinstance(f.get("reserved"),list) or len(f["reserved"])!=6
            or not all(sha(k) for k in f["reserved"]) or len(set(f["reserved"]))!=6
            or f.get("retired")!=[f"M{i:02}" for i in range(len(f["observations"])+1,7)]):
        raise ValueError("Invalid role profile history")
    obs,seen,pairs=[],set(),set()
    for i,r in enumerate(f["observations"],1):
        if (not isinstance(r,dict) or r.get("choice") not in ("A","B","tie","reject_both","unclear")
                or not all(sha(r.get(k)) for k in ("a","b","equation")) or r["a"]==r["b"]
                or r.get("id")!=f"M{i:02}" or r["equation"] in f["reserved"] or r["equation"] in seen
                or type(r.get("qualified")) is not bool or r["qualified"] and r["choice"] not in ("A","B")):
            raise ValueError("Unexpected role trial")
        z=vector(r.get("left"),r.get("right"))
        pair=frozenset((r["left"],r["right"]))
        if pair in pairs:
            raise ValueError("Repeated role contrast")
        pairs.add(pair)
        seen.add(r["equation"])
        if r["choice"] in ("A","B","tie"):
            obs.append((z,r["choice"]))
    summary=spectrum([v for v,_ in obs],NAMES,include_null_space=True)
    if (not obs or summary!=f.get("design") or profile.get("rank")!=summary["rank"]
            or profile.get("terms")!=list(NAMES) or profile.get("n_relative")!=len(obs)
            or profile.get("assessment_sha256")!=f["assessment_sha256"] or
            digest(bayes.fit("relative",NAMES,obs,.75))!=digest(f["direction"])):
        raise ValueError("Role profile does not reproduce the observed design")
    return f


def predict(profile,left,right):
    f=load_fit(profile)
    a,b,z=match(left,right)
    reserved=a["equation"] in f["reserved"]
    rank=f["design"]["rank"]
    known=any(r["equation"]==a["equation"] for r in f["observations"])
    estimate=bayes.relative(f["direction"],z)
    probs=estimate.pop("probabilities")
    direction=winner({k:probs[k] for k in ("A","B")})
    low,high=estimate["utility_delta_interval95"]
    return {"format":"math-reader-roles-prediction-v1",**events.META,"status":"predicted",
            "conditional_on_relative":probs,"top_choice":winner(probs),"strict_direction":direction,
            "utility_contrast":estimate,
            "reject_both_probability":None,"abstention_probability":None,
            "roles":[a["arm"],b["arm"]],"terms":list(NAMES),"delta":z,
            "rank":rank,"observed_equation":known,"reserved_equation":reserved,"profile_sha256":digest(profile),
            "warnings":["controlled_role_comparison_only","conditional_on_relative",
                        *(["training_equation"] if known else []),
                        *(["reserved_for_evaluation"] if reserved else []),
                        *(["uncertain_direction"] if low<=0<=high else []),
                        *(["unidentified_directions"] if rank<3 else [])]}
