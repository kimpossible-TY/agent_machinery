"""Decode independently of the UI. Response time, correctness and preference stay separate."""
from __future__ import annotations

from ..corpus.verify import require
from .design import LIMITS

FORMAT="math-reading-session-v1"
CHOICES=("A","B","tie","reject_both","unclear","weak_A","weak_B")
FLAGS=("background","focus","resize","scroll","overflow","clock","interrupted","no_storage")
POINTERS=("mouse","pen","touch","keyboard","unknown")
DEVICES=("computer","tablet","phone","unknown")
ZOOMS=("smaller","100","larger","unknown")
ROW_FIELDS={"id","ms","events","flags","frame_ms","environment","status","previous"}
FORM_FIELDS={"format","plan_sha256","origin","device","theme","zoom","seen","rows","end","effort"}


def integer(x,lo=0,hi=86400000):
    return type(x) is int and lo<=x<=hi


def _screen(values):
    require(isinstance(values,list) and len(values)==4,"Missing display conditions")
    w,h,dpr,scale=values
    require(integer(w,1,100000) and integer(h,1,100000)
            and all(v is None or integer(v,1,10000) for v in (dpr,scale)),
            "Invalid screen size or scale")
    return {"width_css":w,"height_css":h,"device_pixel_ratio":dpr/100 if dpr else None,
            "pinch_scale":scale/100 if scale else None}


def _response(stage,q,raw):
    events=raw["events"]
    require(isinstance(events,list) and len(events)<=LIMITS["max_events"],"Unexpected selection count")
    multiselect=stage in ("calibration","search")
    max_options=(len(CHOICES) if stage=="preference" else
                 len(q["view"]["opts"])+int(stage=="reason"))
    selected=set()
    done=False
    last=0
    modes=set()
    revisits=0
    seen=set()
    for e in events:
        require(not done and isinstance(e,list) and len(e)==3 and integer(e[0],last,raw["ms"])
                and e[1] in POINTERS and integer(e[2],0,max_options-1),"Invalid or post-answer event")
        last,mode,i=e
        modes.add(mode)
        revisits+=int(i in seen)
        seen.add(i)
        selected.symmetric_difference_update({i})
        done=len(selected)==(2 if multiselect else 1)
    require(done==(raw["status"]=="answer") and (not done or last==raw["ms"]),
            "Last event must freeze the answer and response time together")
    return {"selected":sorted(selected),"action_count":len(events),
            "first_ms":events[0][0] if events else None,
            "pointer":next(iter(modes)) if len(modes)==1 else "mixed" if modes else None,
            "repeated_selections":revisits,"events":events}


def observation(q,raw,session):
    require(isinstance(raw,dict) and set(raw)==ROW_FIELDS and raw["id"]==q["id"]
            and integer(raw["ms"]) and integer(raw["frame_ms"],0,raw["ms"])
            and raw["status"] in ("skip","stop","answer") and integer(raw["previous"],0,100000),
            "Bad exposure order, duration or status")
    flags=raw["flags"]
    require(isinstance(flags,list) and all(t in FLAGS for t in flags) and len(flags)==len(set(flags)),
            "Unsupported interruption flag")
    env=_screen(raw["environment"])
    stage=q["phase"]
    detail=_response(stage,q,raw)
    exclusions=list(flags)
    if raw["ms"]<LIMITS["min_ms"] or raw["ms"]>LIMITS["max_ms"]:
        exclusions.append("duration")
    if raw["frame_ms"]>LIMITS["large_frame_gap_ms"]:
        exclusions.append("large_frame_gap")
    if detail["pointer"] in ("mixed","unknown"):
        exclusions.append("ambiguous_input")
    if raw["previous"] or session["seen"]!="first":
        exclusions.append("previous_or_uncertain_exposure")
    if raw["status"]!="answer":
        exclusions.append(raw["status"])
    result={**detail,"id":q["id"],"view_sha256":q["view_sha256"],"phase":stage,"topic":q["topic"],
            "block":q["block"],"arm":q["arm"],"frame_ms":raw["frame_ms"],"ms":raw["ms"],
            "status":raw["status"],"previous":raw["previous"],"flags":flags,
            "environment":env, "time_exclusions":exclusions}
    if raw["status"]=="answer":
        selected=detail["selected"]
        if stage=="preference":
            y=CHOICES[selected[0]]
            weak=y.startswith("weak_")
            choice=y[-1] if weak else y
            link=q["evidence"]["link_side"]
            changes=q["evidence"]["relations"]["change"]
            result.update(choice=choice,qualified=weak,relation_side=link,
                          selected_relation=choice==link if choice in ("A","B") else None,
                          relation_length_delta=changes["math_chars_delta"]*(1 if link=="B" else -1),
                          related_earlier=q["evidence"]["related_earlier"])
        elif stage=="reason" and selected==[len(q["view"]["opts"])]:
            result.update(deferred=True,correct=None)
            exclusions.append("deferred")
        else:
            result.update(correct=selected==q["key"])
            if stage=="reason":
                result.update(deferred=False)
            else:
                result.update(omitted=sorted(set(q["key"])-set(selected)),
                              extra=sorted(set(selected)-set(q["key"])),
                              first_on_target=detail["events"][0][2] in q["key"])
    result["time_eligible"]=not exclusions
    return result


def decode_session(plan,session):
    require(isinstance(session,dict) and set(session)==FORM_FIELDS and session["format"]==FORMAT
            and session["plan_sha256"]==plan["fingerprint"] and session["origin"] in ("reader","rehearsal")
            and session["device"] in DEVICES and session["theme"] in ("light","dark")
            and session["zoom"] in ZOOMS and session["seen"] in ("first","repeat","unknown")
            and (session["effort"] is None or integer(session["effort"],1,5)),
            "Check the exact plan, device, exposure and effort declarations")
    trials=plan["trials"]
    rows=session["rows"]
    require(isinstance(rows,list) and 0<len(rows)<=len(trials),"Expected an exposed prefix")
    seen=[observation(q,r,session) for q,r in zip(trials,rows)]
    require(not any(r["status"]=="stop" for r in seen[:-1]), "Response after early closure")
    closed=len(rows)<len(trials) or seen[-1]["status"]=="stop"
    require(session["end"]==("closed" if closed else "complete"),"Missing explicit exposure boundary")
    return seen,[q["id"] for q in trials[len(rows):]]
