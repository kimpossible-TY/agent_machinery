"""v0.17, using only synthetic input. No study folder or collected response required."""
from __future__ import annotations

from contextlib import redirect_stderr,redirect_stdout
from copy import deepcopy
from io import StringIO
from math import isclose
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from math_runner.cli import main
from math_runner.study import _compat, corpus, paths
from math_runner.study.active import benchmark, local, model, plans, proofs, trials
from math_runner.study.files import decode, digest, read
from math_runner._publish import json_bytes as _bytes, write as _write
from math_runner.study.paths import article, events


def legacy():
    return {"article":article.example(),"partition":"diagnostic","seconds":150,"sites":[
        dict(source="sum",at=1,target="initial",line=1,scalar=False,argument=None,symbol=None),
        dict(source="wave",at=1,target="space",line=2,scalar=True,argument="x",symbol="n²")]}


def spec():
    return {"format":local.POOL,"entries":[legacy(),benchmark.fixture(1),benchmark.fixture(4),
                                          benchmark.fixture(12)]}


def sample(plan,level="high",visual="low"):
    n=len(plan["graph"]["nodes"])
    row=[["view",800+i,0,600*i,500] for i in range(n)]
    return {"format":events.FORMAT,"origin":"rehearsal","prior":"new_tab","finish":"footer",
            "theme":"dark","elapsed_ms":sum(t[1] for t in row),"intervals":row,
            "plan_sha256":plan["fingerprint"],"effort":{"mental":level,"visual":visual},
            "layouts":[dict(width=368,height=n*600,boxes=[[600*i,600*i+500] for i in range(n)],overflow=[])]}


class Forecast(unittest.TestCase):
    def test_forecast_pins_the_session_page_and_only_replays_legacy_candidate_pins(self):
        from math_runner.personalize import scores

        script = Path(__file__).resolve().parents[1] / "validation/2026-12-24-study-v100/reading.py"
        with patch.object(sys, "path", sys.path.copy()), patch.dict(sys.modules):
            api = runpy.run_path(str(script))
        for edition in ("current", "previous", "legacy"):
            plan, _ = plans.build(api["pool"](), limit=0, legacy=edition == "legacy",
                                  previous=edition == "previous")
            card, = plan["documents"][0]["cards"]
            review = {"name": "review.json", "sha256": digest("review"),
                      "gates": {card["id"]: {"ok": True}}}
            ctx = Path("baseline"), plan, review
            settings = trials._settings(ctx, "reader", "information", 90, 17, False)
            step = trials.decide(ctx, settings, trials._state())
            args = ("step.json", step["fingerprint"], "update.json", digest("previous"))
            with self.subTest(edition=edition), patch.object(trials, "replay", return_value=(ctx, step)), \
                    patch.object(scores, "transport", return_value=(model.PRIOR, {"support": {"bridge": 1}})):
                result = api["predict"](*args)
                self.assertEqual(result["html"], digest(trials.session(plan, step)[1]))
                self.assertNotEqual(result["html"], card["html_sha256"])
                body = {k: v for k, v in result.items() if k != "fingerprint"}
                old = plans.seal(dict(body, html=card["html_sha256"]))
                self.assertEqual(api["predict"](*args, archived=old), result if edition == "current" else old)
                self.assertEqual(api["predict"](*args, archived=result), result)
                self.assertEqual(api["predict"](*args, archived={**old, "fingerprint": digest("bad")}), result)
                self.assertEqual(api["predict"](*args, archived={**old, "extra": True}), result)
                altered = plans.seal(dict(body, html=card["html_sha256"], step=digest("changed")))
                self.assertEqual(api["predict"](*args, archived=altered), result)


class Replacement(unittest.TestCase):
    def test_sign_and_factor_order(self):
        line,w=local.bridge("−φₙ″(x) = ~n²~ φₙ(x)","bₙ″ φₙ = −~n²~ bₙ φₙ","x")
        self.assertEqual(w["factor"],"−bₙ")
        self.assertEqual(line,"bₙ″ φₙ = bₙ φₙ″ = −~n²~ bₙ φₙ")
        self.assertEqual(local.bridge("I = m R²","2K = m R² ω²")[0],"2K = I ω² = m R² ω²")
        self.assertEqual(local.bridge("−I = −R R","p = −z R R")[0],"p = −z I = −z R R")
        self.assertEqual(local.bridge("L = −R","p = −R")[0],"p = L = −R")

    def test_no_symbol_guessing_or_silent_simplification(self):
        for a,b in (("p = x y","v = x"),("u = a+a","t = b a a"),("w = x x","t = x"),
                    ("x = y","x = y"),("L = R","p = R²"),("p = sin(x)","v = sin(x)"),
                    ("p = A/B","w = A/B"),("p = R","a = b = c"),
                    ("~x = y~","z = y"),("x = y","~z = y~"),("u = q(t)","w = q")):
            with self.subTest(a=a,b=b),self.assertRaises(ValueError):
                local.bridge(a,b)
        with self.assertRaises(ValueError):
            local.bridge("a = b","q = b","xx")

    def test_only_one_exact_existing_cue(self):
        self.assertEqual(local._focus("q = z x²","p = ~x²~","x²"),"q = z ~x²~")
        for cur,ref in (("q = ~x²~","p = ~x²~"),("q = x²","p = x²"),("q = kx²","p = ~x²~"),
                        ("q = x² x²","p = ~x²~"),("x²⁰","p = ~x²~"),("x²","p = ~x²~ + x²")):
            with self.assertRaises(ValueError):
                local._focus(cur,ref,"x²")

    def test_verbatim_copy_preserves_multiline(self):
        e=legacy()
        book=e["article"]
        saved=deepcopy(book)
        a,c=local.generate(e,None,4,"fixed",0)
        self.assertIsNone(c[0])
        self.assertEqual(len(a),4)
        self.assertEqual(len(c),4)
        self.assertEqual(a[-1]["reason"],"existing_emphasis")
        v=local.apply(book,c[1])
        self.assertEqual(v["blocks"][3]["items"][1],book["blocks"][0]["items"][1])
        self.assertEqual(v["blocks"][3]["items"][2:],book["blocks"][3]["items"][1:])
        self.assertEqual(book,saved)
        e["sites"][0]["scalar"]=True
        attempts,_=local.generate(e,None,1,"evidence",1)
        self.assertEqual(attempts[0]["reason"],"multi_line_equation")
        self.assertEqual(local.generate(e,None,0,"random",1),([],[None]))
        self.assertEqual(sum(t["charged"] for t in a),4)

    def test_edit_witness_replayed(self):
        e=benchmark.fixture(3)
        _,items=local.generate(e,None,3,"evidence",2)
        for key in ("before","after","block_sha256","proof"):
            p=deepcopy(items[1]);p[key]=None
            with self.assertRaises(ValueError):
                local.apply(e["article"],p)
        book=deepcopy(e["article"])
        book["blocks"][0]["items"][1][1]+=" z"
        with self.assertRaises(ValueError):
            local.apply(book,items[1])

    def test_partition_and_declared_edges(self):
        for change in ("history","site","family","content","shared_block","argument","line","duplicate"):
            s=spec()
            a,b=s["entries"][1:3]
            book=b["article"]
            if change=="history":
                book["history"]="familiar"
            if change=="site":
                b["sites"][0]["target"]="bad"
            if change=="family":
                book["family"]=a["article"]["family"]
            if change=="content":
                book["blocks"]=deepcopy(a["article"]["blocks"])
            if change=="shared_block":
                x=a["article"]["blocks"][0]
                x["items"][0][1]="This is a substantial paragraph from a shared passage."
                book["blocks"][0]=deepcopy(x)
            if change=="argument":
                b["sites"][0]["argument"]="two"
            if change=="line":
                b["sites"][0]["line"]=True
            if change=="duplicate":
                b["sites"]*=2
            with self.subTest(change=change),self.assertRaises(ValueError):
                local.validate_pool(s)

    def test_html_typst_are_quoted_not_programs(self):
        s=spec()
        hostile=r'#read("/sensitive") <script>bad()</script> \ ]'
        s["entries"][1]["article"]["blocks"][0]["items"][0][1]=hostile
        plan,files=plans.build(s)
        self.assertNotIn(b"<script>bad",files["d02v01.html"])
        self.assertIn(b"&lt;script&gt;",files["d02v01.html"])
        self.assertIn(r'text("#read(\"/sensitive\")',files["d02v01.typ"].decode())
        self.assertNotIn(b'\n#read(',files["d02v01.typ"])
        self.assertNotIn(b"sim4",files["d02v01.html"])
        self.assertNotIn(b'"partition"',files["d02v01.html"])
        self.assertNotIn(b'"operation"',files["d02v01.html"])
        for e,c in plans.cards(plan):
            view,html=plans.reader(plan,c["id"])
            self.assertEqual(digest(html),c["html_sha256"])
            self.assertEqual(view["graph"]["nodes"][-1]["block_sha256"],digest(view["article"]["blocks"][-1]))
            self.assertNotIn(b'/*PLAN*/',html)
            self.assertNotIn(b'<!--NOTE-->',html)


class Inference(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.train,cls.held,_=benchmark.catalogue()
        cls.w=model.PRIOR
        cls.rows=cls.train["sim2"]

    def test_normalized_joint_and_direction_of_evidence(self):
        row=self.rows[1]
        p=model.predictive(self.w,row)
        self.assertAlmostEqual(sum(p),1.)
        for dist in row["likelihood"]:
            self.assertTrue(min(dist)>0)
            self.assertAlmostEqual(sum(dist),1.)
        low=model.update(self.w,row,dict(mental="low",visual="low"))
        high=model.update(self.w,row,dict(mental="high",visual="high"))
        self.assertAlmostEqual(sum(low),1.)
        self.assertGreater(model.mean(low,row["utility"]),model.mean(high,row["utility"]))
        self.assertIs(model.update(self.w,row,dict(mental=None,visual=None)),self.w)
        for x in ("unknown",False,0,"B"):
            with self.assertRaises(ValueError):
                model.update(self.w,row,dict(mental=x,visual=None))

    def test_marginalization_identity(self):
        row=self.rows[1]
        for a,b in (("mental","visual"),("visual","mental")):
            partly=model.update(self.w,row,{a:"some",b:None})
            both=model.update(partly,row,{a:None,b:"high"})
            full=model.update(self.w,row,{a:"some",b:"high"})
            self.assertTrue(all(isclose(x,y) for x,y in zip(both,full)))
            self.assertNotEqual(partly,full)

    def test_entropy_not_information(self):
        point=(1.,)+(0.,)*31
        row=self.rows[1]
        self.assertGreater(model.entropy(model.predictive(point,row)),0)
        self.assertAlmostEqual(model.information(point,row),0)
        self.assertAlmostEqual(model.d_optimal(point,row),0)
        self.assertAlmostEqual(model.choice_risk(point,row,self.train),0)
        self.assertGreater(model.information(self.w,row),0)
        self.assertGreater(model.d_optimal(self.w,row),0)
        self.assertGreater(model.choice_risk(self.w,row,self.train),0)
        self.assertEqual(model.choice_risk(self.w,row,{"sim2":self.rows}),0)

    def test_risk_equals_direct_bayes_calculation(self):
        row=self.rows[1]
        group=self.train["sim1"]
        optimal=lambda w:max(model.mean(w,a["utility"]) for a in group)
        by=0.
        for (i,j),mass in zip(model.OUTCOMES,model.predictive(self.w,row)):
            w=model.update(self.w,row,dict(mental=model.LABELS[i],visual=model.LABELS[j]))
            by+=mass*optimal(w)
        self.assertAlmostEqual(by-optimal(self.w),model.choice_risk(self.w,row,{"sim1":group}))

    def test_support_and_paired_margin(self):
        self.assertEqual(model.recommend(self.w,self.rows[1:],{})["status"],"manual_review")
        self.assertEqual(model.recommend(self.w,self.rows,{})["status"],"keep_original")
        good=(1.,)+(0.,)*31
        self.assertEqual(model.recommend(good,self.rows,{"original":1,"bridge":11})["status"],"keep_original")
        self.assertEqual(model.recommend(good,self.rows,{"original":6,"bridge":2})["status"],"review_candidate")
        bad=(0.,)*31+(1.,)
        self.assertEqual(model.recommend(bad,self.rows,{"original":6,"bridge":2})["status"],"keep_original")
        self.assertEqual(model.delta(self.w,self.rows[0],self.rows[0],1.),dict(mean=0.,sd=0.,lower=0.))
        for beta in (True,-1.,float("inf")):
            with self.assertRaises(ValueError):
                model.delta(self.w,self.rows[1],self.rows[0],beta)

    def test_probabilities_permutation_and_budget(self):
        groups={"sim2":self.rows,"sim1":self.train["sim1"][:1]}
        for m in model.METHODS:
            d=model.select(self.w,groups,m,32,300)
            equivalent={k:rows[::-1] for k,rows in reversed(list(groups.items()))}
            self.assertEqual(d,model.select(self.w,equivalent,m,32,300))
            self.assertAlmostEqual(sum(d["probabilities"].values()),1.)
            self.assertGreater(min(d["probabilities"].values()),0.)
            self.assertEqual(d["propensity"],d["probabilities"][d["id"]])
            if m=="random":
                self.assertEqual(d["probabilities"]["sim1-original"],.5)
                self.assertEqual(d["probabilities"]["sim2-original"],.125)
        self.assertIsNone(model.select(self.w,groups,"entropy",32,1))
        d=model.select(self.w,groups,"risk",32,self.train["sim1"][0]["seconds"])
        self.assertEqual(d["id"],"sim1-original")
        self.assertEqual(d["propensity"],1.)
        with self.assertRaises(ValueError):
            model.select(self.w,{"sim2":self.rows+[self.rows[0]]},"risk",32,100)

    def test_paired_synthetic_budget_common_opportunities(self):
        d=benchmark.run(73,2,178)
        self.assertEqual(d,benchmark.run(73,2,178))
        self.assertEqual(d["human_observations"],0)
        self.assertIs(d["promotion"],False)
        for r in d["records"]:
            observed={}
            for summary in r["selection"].values():
                items=summary["history"]
                self.assertTrue(summary["spent"]<=178)
                self.assertEqual(summary["spent"],sum(a["cost"] for a in items))
                families={a["id"].split("-")[0] for a in items}
                self.assertEqual(len(families),len(items))
                self.assertFalse(families & set(self.held))
                for x in items:
                    self.assertEqual(x["labels"],observed.setdefault(x["id"],x["labels"]))
                for world in benchmark.WORLDS:
                    self.assertGreaterEqual(summary[world]["guarded"]["regret"],0.)
            for budget in (1,2):
                counts={c["attempts"] for c in r["generation_"+str(budget)].values()}
                self.assertEqual(counts,{benchmark.TEST*budget})


def synthetic_compiler(source,theme,folder):
    raw=b"%PDF-test-only"+theme.encode()+source
    return raw,{"result":"compiled","sha256":digest(raw)}


def load(path):
    return decode(read(path))


def cli(*args,success=True):
    out,err=StringIO(),StringIO()
    with redirect_stderr(err),redirect_stdout(out):
        code=main(["study",*map(str,args),"--json"])
    if (code==0)!=success:
        raise AssertionError((code,out.getvalue()[:180],err.getvalue()[:180]))
    return decode(out.getvalue()) if success else err.getvalue()


class Session(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        self.s=self.root/"private"/"state"
        self.s.mkdir(parents=True)
        changed=patch.object(corpus,"VALIDATION",self.root)
        changed.start()
        self.addCleanup(changed.stop)
        self.run=self.s/"local"
        self.proof=self.s/"proofs"
        self.audit=self.s/"qa.json"
        self.session=self.s/"record.json"
        self.step=self.s/"step.json"
        self.output=self.s/"update.json"
        self.plan,files=plans.build(spec(),limit=4)
        plans.publish(self.run,files)
        self.pin=self.plan["fingerprint"]
        with patch.object(proofs,"_compile",side_effect=synthetic_compiler):
            proofs.compile_all(self.run,self.plan,self.proof)
        self.form=load(self.proof/"review-template.json")
        for check in self.form["checks"].values():
            check.update(results=dict.fromkeys(proofs.CHECKS,True),note="Synthetic fixture only")
        _write(self.audit,_bytes(self.form))

    def select(self):
        return trials.select(self.run,self.pin,self.audit,"rehearsal","information",120,17,None,None)

    def read_one(self,step=None,record=None):
        step=step or self.select()
        view,_=trials.session(self.plan,step)
        event=record or sample(view)
        _write(self.session,_bytes(event))
        ctx=trials.context(self.run,self.pin,self.audit)
        return trials.observe(ctx,step,self.session)

    def test_pinned_cli_chain_and_tampering(self):
        src=self.s/"pool.json"
        _write(src,_bytes(spec()))
        run=self.s/"cli"
        review=self.s/"review"
        saved=cli("active-plan","--input",src,"--run",run,"--generation-budget",4,"--replay")
        self.assertEqual(saved["run_sha256"],self.pin)
        bind=["--run",run,"--expect-run-sha256",self.pin]
        with patch.object(proofs,"_compile",side_effect=synthetic_compiler):
            cli("active-proof",*bind,"--output",review)
        audit=self.s/"reviewed.json"
        checks=load(review/"review-template.json")
        checks["checks"]=self.form["checks"]
        _write(audit,_bytes(checks))
        args=["active-select",*bind,"--review",audit,"--rehearsal"]
        one=cli(*args,"--output",self.step)
        step=load(self.step)
        self.assertEqual(step["settings"]["policy"],"random")
        self.assertEqual(one["eligible"],8)
        ids={c["id"] for d in self.plan["documents"] if d["partition"]=="learn" for c in d["cards"]}
        self.assertEqual(set(step["draw"]["scores"]),ids)
        self.assertEqual(step["recommendations"]["sim12"]["status"],"withheld")
        self.assertEqual(step["recommendations"]["interval-evolution"]["status"],"keep_original")
        view,html=trials.session(self.plan,step)
        self.assertIn(view["fingerprint"].encode(),html)
        _write(self.session,_bytes(sample(view)))
        collect=["--step",self.step,"--expect-step-sha256",one["step_sha256"]]
        command=["active-observe",*collect,"--events",self.session,"--output",self.output]
        cli(*command,success=False)
        two=cli(*command,"--rehearsal")
        self.assertEqual(two["axes_used"],2)
        self.assertEqual(two["complete_topics"],1)
        cli(*command,"--rehearsal",success=False)
        follow=[*args,"--previous",self.output,"--expect-update-sha256",two["update_sha256"]]
        next_path=self.s/"next.json"
        cli(*follow,"--policy","entropy","--output",next_path,success=False)
        cli(*follow,"--output",next_path)
        nxt=load(next_path)
        self.assertNotEqual(nxt["draw"]["family"],step["draw"]["family"])
        self.assertEqual(nxt["draw"]["eligible_count"],4)
        self.assertNotEqual(nxt["state"]["posterior"],list(model.PRIOR))
        other=self.s/"other.json"
        receipt=self.s/"receipt.json"
        view2,_=trials.session(self.plan,nxt)
        _write(other,_bytes(sample(view2)))
        second=["active-observe","--step",next_path,"--expect-step-sha256",nxt["fingerprint"],
                "--rehearsal","--output",receipt]
        cli(*second,"--events",self.session,success=False)
        cli(*second,"--events",other)
        scan=load(receipt)
        final=self.s/"final.json"
        cli(*args,"--previous",receipt,"--expect-update-sha256",scan["fingerprint"],"--output",final)
        self.assertIsNone(load(final)["draw"])
        self.session.write_bytes(_bytes(sample(view,"low","low")))
        cli(*follow,"--output",self.s/"changed.json",success=False)
        with self.assertRaises(ValueError):
            trials.replay(final,load(final)["fingerprint"],trials.STEP,"rehearsal")

    def test_unchecked_failed_or_changed_evidence(self):
        self.form["checks"]["d02v00"]["results"]["argument"]=None
        self.form["checks"]["d03v01"]["results"]["math"]=False
        self.form["checks"]["d03v02"]["note"]=""
        self.audit.write_bytes(_bytes(self.form))
        d=self.select()
        self.assertEqual(d["recommendations"]["sim1"]["status"],"manual_review")
        self.assertEqual(set(d["draw"]["probabilities"]),{"d03v00","d03v03"})
        (self.proof/"d02v01-dark.pdf").write_bytes(b"%PDF-incorrect")
        with self.assertRaises(ValueError):
            self.select()

    def test_compiler_failure_is_a_gate(self):
        dest=self.s/"uncompiled"
        with patch.object(proofs,"_compile",return_value=(None,{"result":"compile_error"})):
            proofs.compile_all(self.run,self.plan,dest)
        checks=load(dest/"review-template.json")
        for item in checks["checks"].values():
            item.update(results=dict.fromkeys(proofs.CHECKS,True),note="Cannot override missing compilation")
        self.audit.write_bytes(_bytes(checks))
        step=self.select()
        self.assertIsNone(step["draw"])
        self.assertIn("compile_dark",step["gates"]["d02v00"]["blocked"])
        with self.assertRaises(ValueError):
            trials.session(self.plan,step)

    def test_suspended_time_is_not_charged_and_blank_never_repeats(self):
        step=self.select()
        view,_=trials.session(self.plan,step)
        event=sample(view,None,None)
        event["intervals"].insert(1,["suspended",80000])
        event["elapsed_ms"]+=80000
        result=self.read_one(step,event)
        self.assertEqual(result["state"]["posterior"],model.PRIOR)
        self.assertEqual(result["state"]["charged"],step["draw"]["seconds"])
        self.assertEqual(result["status"],"descriptive_only")
        _write(self.output,_bytes(result))
        d=trials.select(self.run,self.pin,self.audit,"rehearsal",None,None,None,self.output,result["fingerprint"])
        self.assertNotEqual(d["draw"]["family"],step["draw"]["family"])

    def test_partial_response_and_overrun(self):
        step=self.select()
        view,_=trials.session(self.plan,step)
        event=sample(view,"high",None)
        for i in range(4):
            event["intervals"].extend([["move",200],["view",39000,0,0,500]])
            event["elapsed_ms"]+=39200
        result=self.read_one(step,event)
        self.assertNotEqual(result["state"]["posterior"],model.PRIOR)
        self.assertEqual(result["state"]["support"],{})
        self.assertEqual(result["state"]["partial"],1)
        self.assertGreater(result["overshoot_seconds"],0)
        self.assertEqual(result["remaining_seconds"],0)

    def test_truncated_seen_or_missing_block_used_descriptively(self):
        step=self.select()
        view,_=trials.session(self.plan,step)
        ctx=trials.context(self.run,self.pin,self.audit)
        for case in ("seen","unknown","limit","toolbar","overflow","unseen","single"):
            record=sample(view)
            if case in ("seen","unknown"):
                record["prior"]=case
            elif case in ("limit","toolbar"):
                record["finish"]=case
            elif case=="overflow":
                record["layouts"][0]["overflow"]=[0]
            else:
                record["intervals"]=record["intervals"][1:] if case=="unseen" else record["intervals"][:1]
                record["elapsed_ms"]=sum(r[1] for r in record["intervals"])
            p=self.s/(case+".json")
            _write(p,_bytes(record))
            result=trials.observe(ctx,step,p)
            self.assertEqual(result["state"]["posterior"],model.PRIOR)
            self.assertEqual(result["complete_topics"],0)
            self.assertTrue(result["state"]["history"][0]["exclusions"])

    def test_binding_prevents_policy_or_origin_swap(self):
        step=self.select()
        other=trials.select(self.run,self.pin,self.audit,"rehearsal","information",121,17,None,None)
        first,_=trials.session(self.plan,step)
        second,_=trials.session(self.plan,other)
        self.assertNotEqual(first["fingerprint"],second["fingerprint"])
        ctx=trials.context(self.run,self.pin,self.audit)
        _write(self.session,_bytes(sample(first)))
        with self.assertRaises(ValueError):
            trials.observe(ctx,other,self.session)
        self.session.write_bytes(_bytes({**sample(first),"origin":"reader"}))
        with self.assertRaises(ValueError):
            trials.observe(ctx,step,self.session)
        step["draw"]["propensity"]+=.1
        step=plans.seal({k:v for k,v in step.items() if k!="fingerprint"})
        _write(self.step,_bytes(step))
        with self.assertRaises(ValueError):
            trials.replay(self.step,step["fingerprint"],trials.STEP,"rehearsal")

    def test_changed_pages_symlink_and_output_boundaries(self):
        f=self.run/"d01v01.html"
        old=read(f)
        f.write_bytes(old+b" ")
        with self.assertRaises(ValueError):
            self.select()
        f.write_bytes(old)
        real=self.s/"real.json"
        self.audit.rename(real)
        self.audit.symlink_to(real)
        with self.assertRaises(ValueError):
            self.select()
        with self.assertRaises(ValueError):
            plans.publish(self.run,{"a":b"x"})
        with self.assertRaises(ValueError):
            plans.publish(self.root/"outside",{"a":b"x"})
        with self.assertRaises(ValueError):
            plans.pin(self.run,self.root/"different/state/source.json")
        with self.assertRaises(ValueError):
            plans.sibling(self.run,"../escaped")
        with self.assertRaises(ValueError):
            plans.restore(self.run,"0"*64)

    def test_legacy_record_is_priority_only(self):
        book=article.example()
        plan,html=paths.materialize()
        paths._publish(plan,html,self.s/"earlier")
        record=sample(plan,"high","high")
        record["origin"]="reader"
        record["intervals"][5:5]=[["reference",850,4,1],["panel",300,4,1]]
        record["elapsed_ms"]+=1150
        _write(self.session,_bytes(record))
        batch=self.s/"earlier.json"
        row=dict(run="earlier",events=self.session.name,plan_sha256=plan["fingerprint"],events_sha256=digest(record))
        _write(batch,_bytes(dict(format=paths.MANIFEST,sessions=[row])))
        p,_=plans.build(spec(),batch,limit=1)
        seen=p["documents"][0]["attempts"][0]
        self.assertEqual(seen["site"]["source"],"wave")
        self.assertEqual(seen["evidence"]["event_ids"],[5])
        self.assertEqual(seen["evidence"]["interpretation"],"priority_only")
        self.assertNotIn("effort",seen["evidence"])
        self.assertEqual(p["spec"]["entries"][0]["article"],book)
        unknown=spec()
        unknown["entries"].pop(0)
        with self.assertRaises(ValueError):
            plans.build(unknown,batch)
        record["effort"]["mental"]="some"
        self.session.write_bytes(_bytes(record))
        with self.assertRaises(ValueError):
            plans.build(spec(),batch)

    def _no_transition_record(self,view,mental="low",visual="low"):
        record=sample(view,mental,visual)
        extent=record["layouts"][0]["height"]
        record["intervals"]=[["view",1000,0,0,extent]]
        record["elapsed_ms"]=1000
        return record

    def _selected_variant(self,step):
        return self._variant_for(self.run,self.pin,self.audit,step)

    def _variant_for(self,run,pin,audit,step):
        ctx=trials.context(run,pin,audit)
        family=step["draw"]["family"]
        variant=next(c for c in trials.groups(ctx[1],ctx[2])[family]
                     if c["id"]==step["draw"]["id"])
        return ctx,variant

    def _fixture(self,name,legacy=False):
        run=self.s/(name+"-run")
        proof=self.s/(name+"-proofs")
        audit=self.s/(name+"-audit.json")
        plan,files=plans.build(spec(),limit=4,legacy=legacy)
        plans.publish(run,files)
        pin=plan["fingerprint"]
        with patch.object(proofs,"_compile",side_effect=synthetic_compiler):
            proofs.compile_all(run,plan,proof)
        form=load(proof/"review-template.json")
        for check in form["checks"].values():
            check.update(results=dict.fromkeys(proofs.CHECKS,True),note="Synthetic fixture only")
        _write(audit,_bytes(form))
        return run,pin,audit,plan

    def test_no_transition_keeps_direct_effort_learning(self):
        step=self.select()
        view,_=trials.session(self.plan,step)
        record=self._no_transition_record(view,"low","low")
        self.session.write_bytes(_bytes(record))
        ctx,variant=self._selected_variant(step)
        result=trials.observe(ctx,step,self.session)
        self.assertEqual(result["assessment"]["transitions"],[])
        self.assertEqual(result["assessment"]["not_observed"],[])
        self.assertEqual(result["assessment"]["blocks_observed"],
                         len(view["graph"]["nodes"]))
        self.assertIn("no_transition",result["assessment"]["exclusions_from_model"])
        labels={"mental":"low","visual":"low"}
        expected=model.update(model.PRIOR,variant,labels)
        self.assertNotEqual(expected,model.PRIOR)
        self.assertEqual(result["state"]["posterior"],expected)
        self.assertEqual(result["state"]["support"],{variant["operation"]:1})
        self.assertEqual(result["complete_topics"],1)
        summary=result["state"]["history"][-1]
        self.assertEqual(summary["axes_used"],2)
        self.assertEqual(summary["exclusions"],[])
        self.assertEqual(summary["effort"],labels)
        self.assertEqual(summary["active_proxy_ms"],1000)
        self.assertEqual(summary["reserved_seconds"],step["draw"]["seconds"])
        self.assertEqual(summary["charged_seconds"],step["draw"]["seconds"])
        self.assertEqual(result["state"]["charged"],step["draw"]["seconds"])
        self.assertEqual(result["remaining_seconds"],
                         120-step["draw"]["seconds"])
        self.assertEqual(result["overshoot_seconds"],0)
        self.assertEqual(result["status"],"updated")

    def test_no_transition_partial_and_invalid_responses_not_overcredited(self):
        step=self.select()
        view,_=trials.session(self.plan,step)
        ctx,variant=self._selected_variant(step)
        # One reported axis still updates the posterior as a partial response.
        partial=self._no_transition_record(view,"high",None)
        self.session.write_bytes(_bytes(partial))
        result=trials.observe(ctx,step,self.session)
        self.assertEqual(result["assessment"]["transitions"],[])
        self.assertIn("no_transition",result["assessment"]["exclusions_from_model"])
        labels={"mental":"high","visual":None}
        self.assertEqual(result["state"]["posterior"],
                         model.update(model.PRIOR,variant,labels))
        self.assertEqual(result["state"]["support"],{})
        self.assertEqual(result["state"]["partial"],1)
        self.assertEqual(result["state"]["history"][-1]["axes_used"],1)
        self.assertEqual(result["state"]["history"][-1]["exclusions"],[])
        # Incomplete/truncated observations remain descriptive only.
        for change,reason in (("finish","toolbar"),("finish","limit")):
            invalid=self._no_transition_record(view,"low","low")
            invalid[change]=reason
            self.session.write_bytes(_bytes(invalid))
            blocked=trials.observe(ctx,step,self.session)
            self.assertEqual(blocked["state"]["posterior"],model.PRIOR)
            self.assertEqual(blocked["state"]["support"],{})
            self.assertEqual(blocked["complete_topics"],0)
            self.assertEqual(blocked["state"]["partial"],0)
            self.assertEqual(blocked["status"],"descriptive_only")
            exclusions=blocked["state"]["history"][-1]["exclusions"]
            self.assertTrue(exclusions)
            self.assertNotIn("no_transition",exclusions)
            self.assertEqual(blocked["state"]["history"][-1]["axes_used"],0)
        # A missing prerequisite/target block still prevents response credit.
        missing=self._no_transition_record(view,"low","low")
        extent=missing["layouts"][0]["height"]
        missing["intervals"]=[["view",1000,0,extent//3,extent*2//3]]
        missing["elapsed_ms"]=1000
        self.session.write_bytes(_bytes(missing))
        blocked=trials.observe(ctx,step,self.session)
        self.assertEqual(blocked["assessment"]["transitions"],[])
        self.assertTrue(blocked["assessment"]["not_observed"])
        self.assertEqual(blocked["state"]["posterior"],model.PRIOR)
        self.assertEqual(blocked["state"]["support"],{})
        self.assertEqual(blocked["state"]["history"][-1]["axes_used"],0)
        self.assertIn("unseen_prerequisite_or_target_block",
                      blocked["state"]["history"][-1]["exclusions"])
        # Corrupted or malformed records fail closed without crediting effort.
        corrupted=self._no_transition_record(view,"low","low")
        corrupted["effort"]["mental"]="unknown"
        self.session.write_bytes(_bytes(corrupted))
        with self.assertRaises(ValueError):
            trials.observe(ctx,step,self.session)

    def test_legacy_plan_replays_original_scoring_and_rejects_cross_version(self):
        previous,files=plans.build(spec(),previous=True)
        self.assertEqual(previous["fingerprint"],"4d501d0a38f13fdc575a589f5eb26f569e8106ec2439d213637c30e4215125a6")
        self.assertFalse(plans.is_legacy(previous))
        plans.publish(self.s/"previous-reader",files)
        self.assertEqual(plans.restore(self.s/"previous-reader",previous["fingerprint"]),previous)
        lrun,lpin,laudit,lplan=self._fixture("legacy",True)
        self.assertEqual(lplan["protocol"]["runner"],"0.17.0")
        self.assertEqual(lplan["protocol"]["code"],_compat.ISSUED)
        self.assertEqual(plans.restore(lrun,lpin),lplan)
        self.assertNotEqual(self.plan["protocol"]["code"],_compat.ISSUED)
        self.assertTrue(plans.is_legacy(lplan))
        self.assertFalse(plans.is_legacy(self.plan))

        lstep=trials.select(lrun,lpin,laudit,"rehearsal","information",120,17,None,None)
        lview,_=trials.session(lplan,lstep)
        lrecord=self._no_transition_record(lview,"low","low")
        lsession=self.s/"legacy-session.json"
        _write(lsession,_bytes(lrecord))
        lctx,lvariant=self._variant_for(lrun,lpin,laudit,lstep)
        lresult=trials.observe(lctx,lstep,lsession)
        self.assertEqual(lresult["assessment"]["transitions"],[])
        self.assertEqual(lresult["assessment"]["not_observed"],[])
        self.assertIn("no_transition",lresult["assessment"]["exclusions_from_model"])
        self.assertEqual(lresult["state"]["posterior"],model.PRIOR)
        self.assertEqual(lresult["state"]["support"],{})
        self.assertEqual(lresult["state"]["partial"],0)
        self.assertEqual(lresult["complete_topics"],0)
        self.assertEqual(lresult["status"],"descriptive_only")
        self.assertEqual(lresult["state"]["history"][-1]["exclusions"],["no_transition"])
        self.assertEqual(lresult["state"]["history"][-1]["axes_used"],0)
        lpartial=self._no_transition_record(lview,"high",None)
        lsession.write_bytes(_bytes(lpartial))
        partial_result=trials.observe(lctx,lstep,lsession)
        self.assertEqual(partial_result["state"]["posterior"],model.PRIOR)
        self.assertEqual(partial_result["state"]["partial"],0)
        self.assertEqual(partial_result["status"],"descriptive_only")
        self.assertEqual(partial_result["state"]["history"][-1]["exclusions"],["no_transition"])
        invalid=self._no_transition_record(lview,"low","low")
        invalid["finish"]="toolbar"
        lsession.write_bytes(_bytes(invalid))
        blocked=trials.observe(lctx,lstep,lsession)
        self.assertEqual(blocked["state"]["posterior"],model.PRIOR)
        self.assertEqual(blocked["state"]["history"][-1]["axes_used"],0)
        self.assertIn("early_stop",blocked["state"]["history"][-1]["exclusions"])
        corrupted=self._no_transition_record(lview,"low","low")
        corrupted["effort"]["visual"]="unknown"
        lsession.write_bytes(_bytes(corrupted))
        with self.assertRaises(ValueError):
            trials.observe(lctx,lstep,lsession)

        step=self.select()
        view,_=trials.session(self.plan,step)
        self.session.write_bytes(_bytes(self._no_transition_record(view,"low","low")))
        ctx,variant=self._selected_variant(step)
        current=trials.observe(ctx,step,self.session)
        self.assertEqual(current["state"]["posterior"],
                         model.update(model.PRIOR,variant,{"mental":"low","visual":"low"}))
        self.assertEqual(current["state"]["support"],{variant["operation"]:1})
        self.assertEqual(current["status"],"updated")
        self.assertEqual(current["state"]["history"][-1]["exclusions"],[])
        self.assertNotEqual(lresult["state"]["posterior"],current["state"]["posterior"])

        lsession.write_bytes(_bytes(lrecord))
        lupdate_path=self.s/"legacy-update.json"
        _write(lupdate_path,_bytes(lresult))
        lstep_path=self.s/"legacy-step.json"
        _write(lstep_path,_bytes(lstep))
        self.assertEqual(trials.replay(lstep_path,lstep["fingerprint"],trials.STEP,"rehearsal")[1],lstep)
        self.assertEqual(trials.replay(lupdate_path,lresult["fingerprint"],trials.UPDATE,"rehearsal")[1],lresult)
        lsession.write_bytes(_bytes({**lrecord,"theme":"light"}))
        with self.assertRaises(ValueError):
            trials.replay(lupdate_path,lresult["fingerprint"],trials.UPDATE,"rehearsal")
        lsession.write_bytes(_bytes(lrecord))
        cstep_path=self.s/"current-step.json"
        cupdate_path=self.s/"current-update.json"
        _write(cstep_path,_bytes(step))
        _write(cupdate_path,_bytes(current))
        self.assertEqual(trials.replay(cstep_path,step["fingerprint"],trials.STEP,"rehearsal")[1],step)
        self.assertEqual(trials.replay(cupdate_path,current["fingerprint"],trials.UPDATE,"rehearsal")[1],current)
        self.session.write_bytes(_bytes(self._no_transition_record(view,"high","high")))
        with self.assertRaises(ValueError):
            trials.replay(cupdate_path,current["fingerprint"],trials.UPDATE,"rehearsal")
        self.session.write_bytes(_bytes(self._no_transition_record(view,"low","low")))

        with patch.object(plans,"is_legacy",return_value=False):
            crossed=trials.observe(lctx,lstep,lsession)
        self.assertNotEqual(crossed["state"]["posterior"],model.PRIOR)
        crossed_path=self.s/"legacy-crossed-update.json"
        _write(crossed_path,_bytes(crossed))
        with self.assertRaises(ValueError):
            trials.replay(crossed_path,crossed["fingerprint"],trials.UPDATE,"rehearsal")
        with patch.object(plans,"is_legacy",return_value=True):
            old_scored=trials.observe(ctx,step,self.session)
        self.assertEqual(old_scored["state"]["posterior"],model.PRIOR)
        old_path=self.s/"current-crossed-update.json"
        _write(old_path,_bytes(old_scored))
        with self.assertRaises(ValueError):
            trials.replay(old_path,old_scored["fingerprint"],trials.UPDATE,"rehearsal")

        first_path=self.s/"legacy-first-update.json"
        _write(first_path,_bytes(lresult))
        nxt=trials.select(lrun,lpin,laudit,"rehearsal",None,None,None,first_path,lresult["fingerprint"])
        nxt_view,_=trials.session(lplan,nxt)
        nxt_session=self.s/"legacy-second-session.json"
        _write(nxt_session,_bytes(self._no_transition_record(nxt_view,"low","low")))
        nxt_ctx=trials.context(lrun,lpin,laudit)
        with patch.object(plans,"is_legacy",return_value=False):
            mixed=trials.observe(nxt_ctx,nxt,self.s/"legacy-second-session.json")
        mixed_path=self.s/"legacy-mixed-update.json"
        _write(mixed_path,_bytes(mixed))
        with self.assertRaises(ValueError):
            trials.replay(mixed_path,mixed["fingerprint"],trials.UPDATE,"rehearsal")

    def test_versions_reject_changed_manifests_plans_and_events(self):
        lrun,lpin,laudit,lplan=self._fixture("legacy",True)
        for run,pin,plan in ((lrun,lpin,lplan),(self.run,self.pin,self.plan)):
            with self.assertRaises(ValueError):
                plans.restore(run,"0"*64)
            path=run/"plan.json"
            original=read(path)
            try:
                changed=decode(original)
                changed["protocol"]={**changed["protocol"],"code":"0"*64}
                changed.pop("fingerprint")
                changed=plans.seal(changed)
                path.write_bytes(_bytes(changed))
                with self.assertRaises(ValueError):
                    plans.restore(run,changed["fingerprint"])
                path.write_bytes(original+b" ")
                with self.assertRaises(ValueError):
                    plans.restore(run,pin)
            finally:
                path.write_bytes(original)
            page=run/"d01v01.html"
            original_page=read(page)
            try:
                page.write_bytes(original_page+b" ")
                with self.assertRaises(ValueError):
                    plans.restore(run,pin)
            finally:
                page.write_bytes(original_page)
            self.assertEqual(plans.restore(run,pin),plan)

        for run,plan,other in ((lrun,lplan,self.plan),(self.run,self.plan,lplan)):
            path=run/"plan.json"
            original=read(path)
            try:
                changed=decode(original)
                changed["protocol"]={**changed["protocol"],
                                     "runner":other["protocol"]["runner"],
                                     "code":other["protocol"]["code"]}
                changed.pop("fingerprint")
                changed=plans.seal(changed)
                path.write_bytes(_bytes(changed))
                with self.assertRaises(ValueError):
                    plans.restore(run,changed["fingerprint"])
            finally:
                path.write_bytes(original)

        source_plan,html=paths.materialize()
        paths._publish(source_plan,html,self.s/"earlier-version")
        record=sample(source_plan,"low","low")
        record["origin"]="reader"
        evidence_session=self.s/"evidence-session.json"
        _write(evidence_session,_bytes(record))
        batch=self.s/"versions.json"
        row=dict(run="earlier-version",events=evidence_session.name,
                 plan_sha256=source_plan["fingerprint"],events_sha256=digest(record))
        _write(batch,_bytes(dict(format=paths.MANIFEST,sessions=[row])))
        built=[]
        for legacy,name in ((False,"current-evidence-run"),(True,"legacy-evidence-run")):
            p,files=plans.build(spec(),batch,limit=1,legacy=legacy)
            run=self.s/name
            plans.publish(run,files)
            plans.restore(run,p["fingerprint"])
            built.append((run,p["fingerprint"]))
        original_batch=read(batch)
        try:
            changed=decode(original_batch)
            changed["sessions"][0]["events_sha256"]="0"*64
            batch.write_bytes(_bytes(changed))
            for run,pin in built:
                with self.assertRaises(ValueError):
                    plans.restore(run,pin)
        finally:
            batch.write_bytes(original_batch)
        for run,pin in built:
            plans.restore(run,pin)


class ControlReserve(unittest.TestCase):
    def test_weight_and_cost(self):
        train,_,_=benchmark.catalogue()
        w=model.PRIOR
        baseline=model.select(w,train,"random",14,360)
        self.assertEqual(baseline,model.select(w,train,"random",14,360,protect=True))
        protected=model.select(w,train,"information",14,360,protect=True)
        self.assertEqual(protected["original_weight"],.3)
        self.assertEqual(protected["uniform_weight"],.2)
        self.assertAlmostEqual(sum(protected["probabilities"].values()),1.)
        self.assertTrue(all(protected["probabilities"][k+"-original"]>=.3/len(train) for k in train))
        for seed in range(5):
            _,_,log,left=benchmark._train(train,seed,11,"information",360,protect=True)
            done=0
            for row in log:
                self.assertEqual(row["original_weight"],.3 if done<2 else 0.)
                done+=row["id"].endswith("-original") and None not in row["labels"].values()
            self.assertEqual(left+sum(r["cost"] for r in log),360)

    def test_legacy_render_keeps_subscripts_and_reminder_distinct(self):
        s=spec()
        s["entries"][1]["article"]["blocks"][-1]["items"].append(["eq","∫_{Ω} q dx = V"])
        p,files=plans.build(s,limit=4)
        self.assertIn("∫<sub>Ω</sub>",files["d02v02.html"].decode())
        self.assertIn('sub(text("Ω"))',files["d02v02.typ"].decode())
        for c in p["documents"][0]["cards"]:
            html=files[c["id"]+".html"]
            self.assertEqual('aria-description="앞 식"' in html.decode(),c["operation"]=="recall")
            self.assertEqual(b"line:not(.reminder)" in html,c["operation"]=="recall")
