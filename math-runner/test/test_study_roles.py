"""Role separation and a small reader model. Synthetic observations only."""
from __future__ import annotations

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from math_runner import reader_policy
from math_runner.cli import main
from math_runner.config import MathRunnerConfig
from math_runner.study import events, structure_profile as sp, sentence_roles as sr
from math_runner.study import role_model as rm, role_trials as rt
from math_runner.study.files import digest
from math_runner.study.measure import measure

if __package__:
    from .test_study_structure_profile import dump, passage
else:
    from test_study_structure_profile import dump, passage

CONFIG=MathRunnerConfig.from_env()
SYNTAX=Path(CONFIG.typst_lint_bin).resolve().parent


def annotate(text,role=None,fragment=None):
    words=fragment or text.splitlines()[0]
    key={"source_sha256":digest(text.encode()),"lines":[1,len(text.splitlines())]}
    eq=next(line for line in text.splitlines() if line.startswith("$"))
    steps={**key,"rubric":"d","context":{"physical_intuition":0.,"problem_latency":0.},
           "steps":[{"id":"s","formula":eq,"verbal":words}]}
    relations=None
    if role:
        relations={**key,"items":[{"id":"w","kind":role,"verbal":words,"formula":None}],
                   "links":[["w","restates" if role=="narration" else "complements","s"]]}
    return measure(text,SYNTAX,steps=steps,structure=True,relations=relations)


class SentenceRoles(unittest.TestCase):
    def test_v07_guidance_and_equality_explanation_are_possible_not_verified(self):
        for sentence,kind in (("Dividing by the product separates the two second derivatives into a sum of ratios.","purpose"),
                              ("Differentiate the equation and multiply on the left by the inverse matrix.","purpose"),
                              ("The double-angle term integrates to zero, leaving half the length of the period.","justification"),
                              ("By the chain rule, the terms cancel.","justification"),
                              ("상수항을 없애기 위해 양변을 미분한다.","purpose"),
                              ("선형성에 의해 두 항을 분리할 수 있다.","justification")):
            for text in (sentence+"\n$ f' = 2 x. $","$ f' = 2 x. $\n"+sentence):
                with self.subTest(sentence=sentence):
                    result=annotate(text,fragment=sentence)
                    s,=result["sentence_roles"]["sentences"]
                    self.assertEqual(s["roles"],[kind])
                    self.assertEqual(s["basis"],"wording")
                    self.assertEqual(s["reviewed_links"],[])
                    self.assertFalse(result["reader_advice"]["counts"])
                    self.assertNotIn(sentence,str(result))
                    if text.startswith(sentence):
                        # Preserve the old measurement but leave it out of the editing policy.
                        self.assertEqual(result["structure"]["signals"]["formula_lag"],1)
                        self.assertEqual(s["nearby"][0]["order"],"before")
                    else:
                        self.assertEqual(s["nearby"][0]["order"],"after")

    def test_wording_can_be_mixed_and_korean_byte_offsets_remain_valid(self):
        text=("첫 문장이다. To compute the energy, add velocity times acceleration plus the other term.\n"
              "$ E'=0. $")
        result=measure(text,SYNTAX,structure=True)
        first,second=result["sentence_roles"]["sentences"]
        self.assertEqual(first["basis"],"unknown")
        self.assertEqual(second["roles"],["purpose","narration"])
        loc=second["evidence"]
        self.assertEqual(digest(text.encode()[loc["start"]:loc["end"]]),loc["sha256"])
        self.assertEqual(result["sentence_roles"]["counts"]["mixed"],1)
        self.assertIn("show_calculation",result["reader_advice"]["counts"])
        self.assertIn("place_calculation",result["reader_advice"]["counts"])

    def test_automatic_classification_never_uses_code_or_hidden_text(self):
        text=('`To isolate` // because\n#let s = "times x plus y"\n$ "By the chain rule" $\n\n'
              "We obtain a limit.\n\nTo determine the sign, expand the product.")
        result=measure(text,SYNTAX,lines="1:5",structure=True)
        self.assertEqual(result["sentence_roles"]["counts"]["wording"],{})
        self.assertFalse(result["reader_advice"]["counts"])
        self.assertEqual(result["reader_advice"]["role_summary"]["examples"],[])

    def test_declared_narration_is_not_inferred_from_legacy_restatement(self):
        text="Add two and three to get five.\n$ 2+3=5. $"
        x=annotate(text,"narration")
        item,=x["sentence_roles"]["sentences"]
        self.assertEqual((item["basis"],item["roles"]),("declared",["narration"]))
        self.assertEqual(item["reviewed_links"][0]["step"],"s")
        self.assertEqual(rm.reviewed(x)["arm"],"narration")
        self.assertEqual(x["reader_advice"]["counts"],{"place_calculation":1})
        with self.assertRaises(ValueError):
            rm.reviewed(annotate(text))
        y=annotate(text,"calculation")
        self.assertFalse(y["sentence_roles"]["counts"]["declared"])

    def test_declared_split_clauses_and_conflict(self):
        t="To identify the slope, divide the difference by the increment.\n$ m=b/a. $"
        head={"source_sha256":digest(t.encode()),"lines":[1,2]}
        spec={**head,"rubric":"test","context":{},"steps":[{"id":"s","formula":"m=b/a","verbal":None}]}
        rel={**head,"items":[{"id":"x","kind":"purpose","verbal":"To identify the slope","formula":None},
                             {"id":"y","kind":"narration","verbal":"divide the difference by the increment","formula":None}],
             "links":[["x","complements","s"],["y","restates","s"]]}
        out=measure(t,SYNTAX,steps=spec,relations=rel)
        s,=out["sentence_roles"]["sentences"]
        self.assertEqual(s["roles"],["purpose","narration"])
        self.assertTrue(out["reader_advice"]["counts"])
        rel["links"][0][1]="restates"
        s,=measure(t,SYNTAX,steps=spec,relations=rel)["sentence_roles"]["sentences"]
        self.assertEqual(s["basis"],"conflict")
        self.assertEqual(s["roles"],[])
        rel["links"][1][1]="complements"
        with self.assertRaises(ValueError):
            measure(t,SYNTAX,steps=spec,relations=rel)

    def test_target_only_repair_prompt_omits_other_sentence_roles_and_free_text(self):
        text="To isolate the unknown, subtract the constant.\n$ y=x-b. $\n\nBy the chain rule, the rest follows."
        note=reader_policy.scoped(reader_policy.inspect_text(text,CONFIG),[(1,2)])
        self.assertEqual(note["role_summary"]["wording"],{"purpose":1})
        self.assertNotIn("role_rows",note)
        before=reader_policy.prompt()
        prompt=reader_policy.repair_prompt(text,CONFIG,[(1,2)])
        self.assertIn(before,prompt)
        self.assertIn("L0001 possible purpose",prompt)
        self.assertNotIn("L0004",prompt)
        self.assertNotIn("subtract the constant",prompt)
        self.assertIn("justification",before)
        self.assertIn("narration",before)

    def test_measure_cli_role_alias_no_source_in_stdout(self):
        with TemporaryDirectory() as name:
            src=Path(name)/"trial.typ"
            src.write_text("By the product rule, the result follows.\n$ (x x)'=2x. $")
            stream=StringIO()
            with redirect_stdout(stream):
                self.assertEqual(main(["study","measure",str(src),"--roles"]),0)
            result=json.loads(stream.getvalue())
            self.assertEqual(result["sentence_roles"]["counts"]["wording"],{"justification":1})
            self.assertNotIn("product rule",stream.getvalue())
            self.assertFalse(result["sentence_roles"]["gate_changed"] or result["call_count"])

def reference():
    data,writing,obs={},{},[]
    for i in range(2):
        k=f"Legacy{i}"
        points=dict(passage(k,s) for s in ("math","words"))
        data.update(points)
        writing.update({h:r["writing"] for h,r in points.items()})
        a,b=points
        obs.append({"id":"X"+str(i),"topic":k,"a":a,"b":b,"choice":"A" if i else "tie"})
    return sp.profile(events.fit_profile(obs,writing,.75,([],{},[]),{}),{"format":sp.CORPUS,"by_passage":data})


def sample():
    labels={"bare":None,"purpose":"To identify the coefficient, expand the bracket.",
            "justification":"The distributive law gives this equality.",
            "narration":"The sum of the first term plus the constant is the result."}
    order=[(1,0),(2,3),(0,2),(3,1),(3,0),(1,2)]
    def arm(i):
        name=rm.ARMS[i]
        return {"role":name,"text":labels[name]}
    result={}
    for i,group in enumerate(("training","holdout")):
        pairs=[]
        for j,(a,b) in enumerate(order):
            if i:
                a,b=b,a
            t=6*i+j+2
            pairs.append({"topic":f"Pattern {t}","stem":f"Expand the product with coefficient {t}.",
                          "equation":f"{t}(x+1)={t}x+{t}.",
                          "position":"before" if (j+i)%2 else "after","a":arm(a),"b":arm(b)})
        result[group]={"format":rt.POOL,"pairs":pairs}
    return result


def answers(labels,prefix="M"):
    return ("id,choice,reason,seconds\n"+"".join(
        f"{prefix}{i:02},{x},,\n" for i,x in enumerate(labels,1))).encode()


class RoleTrials(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prev=reference()
        cls.pool=sample()
        cls.raw=answers(("A","동등","B","둘 다 별로","판단 보류","B"))
        cls.plan=rt.plan(cls.prev,cls.pool,SYNTAX)
        cls.fitted=rt.finish(cls.plan,cls.plan,cls.raw,fit=True)
        cls.second=rt.plan(cls.prev,cls.pool,SYNTAX,cls.fitted)

    def test_reserved_tasks_and_role_order_reversal(self):
        self.assertEqual(self.plan["potential"]["rank"],3)
        self.assertAlmostEqual(self.plan["potential"]["condition_number"],2.)
        self.assertEqual(self.second["potential"]["rank"],3)
        self.assertEqual(self.second["precommitted_sha256"],self.plan["precommitted_sha256"])
        self.assertEqual(self.second["reserved"],[q["equation"] for q in self.second["selected"]])
        for q,r in zip(self.plan["selected"],self.second["selected"],strict=True):
            self.assertNotEqual(q["equation"],r["equation"])
            self.assertNotEqual(q["position"],r["position"])
            self.assertEqual(q["delta"],[-v for v in r["delta"]])
            self.assertAlmostEqual(sum(r["v08"].values()),1)
            self.assertEqual(set(r["v08"]),{"A","B","tie"})
            self.assertAlmostEqual(q["v08"]["A"],q["v08"]["B"])
        self.assertNotIn("Expand the product",json.dumps(self.plan))

    def test_only_decided_relative_events_add_rows_and_qualifications_do_not_train(self):
        raw=self.raw
        weak={"qualified":{"M03":"B"},"answers_sha256":digest(raw)}
        result=rt.finish(self.plan,self.plan,raw,qualified=weak)
        self.assertEqual(result["n_relative"],4)
        self.assertEqual(result["strict_design"]["rows"],3)
        self.assertEqual(result["relative_design"]["rank"],3)
        self.assertEqual(result["scores"]["v08"]["n"],4)
        self.assertEqual(result["scores"]["v08"]["strict_undecided"],3)
        self.assertEqual(result["n_qualified"],1)
        fit=rt.finish(self.plan,self.plan,raw,qualified=weak,fit=True)
        self.assertEqual(fit["fit"]["direction"],self.fitted["fit"]["direction"])
        self.assertTrue(fit["fit"]["observations"][2]["qualified"])
        with self.assertRaises(ValueError):
            rt.finish(self.plan,self.plan,raw,qualified={**weak,"qualified":{"M03":"A"}})

    def test_partial_and_closed_responses_retain_their_meaning(self):
        raw=answers(("tie","unclear","","","",""))
        partial=rt.finish(self.plan,self.plan,raw)
        self.assertEqual(partial["status"],"incomplete")
        with self.assertRaises(ValueError):
            rt.finish(self.plan,self.plan,raw,fit=True)
        saved=rt.finish(self.plan,self.plan,raw,close_after="M02",fit=True)
        self.assertEqual(saved["fit"]["retired"],["M03","M04","M05","M06"])
        self.assertEqual(saved["rank"],1)
        self.assertIn("incomplete_role_span",saved["warnings"])
        with self.assertRaises(ValueError):
            rt.finish(self.plan,self.plan,answers(("A","","B","","","")),close_after="M03")
        missing=answers(["reject_both"]*6)
        self.assertFalse(rt.finish(self.plan,self.plan,missing)["eligible_for_update"])
        with self.assertRaises(ValueError):
            rt.finish(self.plan,self.plan,missing,fit=True)

    def test_holdout_is_never_refitted_but_forecasts_match_predict(self):
        raw=answers("ABBABA","N")
        assessment=rt.finish(self.second,self.second,raw)
        self.assertEqual(assessment["new_training_rows"],0)
        self.assertFalse(assessment["eligible_for_update"])
        with self.assertRaises(ValueError):
            rt.finish(self.second,self.second,raw,fit=True)
        q=self.pool["holdout"]["pairs"][0]
        a,b=[rt.measurement(q,k,SYNTAX) for k in ("a","b")]
        before=rm.predict(self.fitted,a,b)
        after=rm.predict(self.fitted,b,a)
        self.assertEqual(before["conditional_on_relative"],self.second["selected"][0]["v08"])
        self.assertTrue(before["reserved_equation"])
        self.assertFalse(before["observed_equation"])
        self.assertAlmostEqual(before["conditional_on_relative"]["A"],after["conditional_on_relative"]["B"])
        self.assertAlmostEqual(before["conditional_on_relative"]["tie"],after["conditional_on_relative"]["tie"])
        self.assertIsNone(before["reject_both_probability"])
        self.assertAlmostEqual(before["utility_contrast"]["utility_delta_interval95"][0],
                               -after["utility_contrast"]["utility_delta_interval95"][1])
        self.assertAlmostEqual(before["utility_contrast"]["p_positive_delta"]+
                               after["utility_contrast"]["p_positive_delta"],1.)

    def test_an_equal_forecast_is_distinct_from_a_prediction_of_reader_indifference(self):
        q=self.pool["holdout"]["pairs"][0]
        a,b=[rt.measurement(q,k,SYNTAX) for k in ("a","b")]
        tied=rt.finish(self.plan,self.plan,answers(["tie"]*6),fit=True)
        pred=rm.predict(tied,a,b)
        self.assertEqual(pred["top_choice"],"tie")
        self.assertEqual(pred["strict_direction"],"undecided")
        self.assertIn("uncertain_direction",pred["warnings"])
        self.assertAlmostEqual(pred["utility_contrast"]["p_positive_delta"],.5)
        # A decision on justification versus narration leaves a disjoint pair
        # (bare versus purpose) with symmetric utilities and no observed ties.
        sparse=rt.finish(self.plan,self.plan,answers(["unclear","A"]+["unclear"]*4),fit=True)
        pred=rm.predict(sparse,a,b)
        self.assertEqual(pred["top_choice"],"undecided")
        self.assertEqual(pred["strict_direction"],"undecided")
        self.assertIn("unidentified_directions",pred["warnings"])

    def test_context_annotations_must_also_match(self):
        q=self.pool["training"]["pairs"][0]
        left=rt.measurement(q,"a",SYNTAX)
        text=q["stem"]+"\n\n"+rt.body(q,"b")
        key={"source_sha256":digest(text.encode()),"lines":[3,3]}
        steps={**key,"rubric":q["topic"],"context":{"problem_latency":1.,"physical_intuition":0.},
               "steps":[{"id":"main","formula":rt.display(q),"verbal":None}]}
        right=measure(text,SYNTAX,"3:3",steps=steps,structure=True)
        self.assertEqual(rm.reviewed(left)["context"],rm.reviewed(right)["context"])
        with self.assertRaisesRegex(ValueError,"context"):
            rm.match(left,right)

    def test_changed_context_formula_side_and_unreviewed_roles_fail(self):
        q=self.pool["training"]["pairs"][1]
        a,b=[rt.measurement(q,k,SYNTAX) for k in ("a","b")]
        for changes in ({"stem":"Another task."},{"equation":"2 x = x + x."},{"position":"after"}):
            other=rt.measurement({**q,**changes},"b",SYNTAX)
            with self.assertRaises(ValueError):
                rm.match(a,other)
        corrupt=deepcopy(a)
        layer=corrupt["sentence_roles"]
        layer["sentences"][0]["roles"]=["purpose"]
        layer["roles_sha256"]=digest({k:v for k,v in layer.items() if k!="roles_sha256"})
        with self.assertRaises(ValueError):
            rm.match(corrupt,b)

    def test_stale_stimulus_pool_tampered_probabilities_and_retired_items(self):
        base=self.prev["fit"]
        for fault in ("topic","equation","order","extra","reply","leak"):
            data=deepcopy(self.pool)
            x,y=data["training"]["pairs"][:2]
            r=data["holdout"]["pairs"][0]
            if fault=="topic":
                r["topic"]=x["topic"]
            elif fault=="equation":
                r["equation"]=x["equation"]
            elif fault=="order":
                r["a"],r["b"]=r["b"],r["a"]
            elif fault=="extra":
                data["holdout"]["pairs"].append(y)
            elif fault=="reply":
                x["choice"]="A"
            elif fault=="leak":
                y["topic"]="Legacy0"
            with self.subTest(fault=fault),self.assertRaises(ValueError):
                rt._check_pool(data,base)
        edit=deepcopy(self.plan)
        edit["selected"][1]["v08"]["A"]=.25
        edit["plan_sha256"]=digest({k:v for k,v in edit.items() if k!="plan_sha256"})
        with self.assertRaises(ValueError):
            rt.finish(self.plan,edit,self.raw)
        corrupted=deepcopy(self.fitted)
        corrupted["fit"]["direction"]["coefficients"][0]+=.1
        corrupted["fit_sha256"]=digest(corrupted["fit"])
        with self.assertRaises(ValueError):
            rm.load_fit(corrupted)
        with self.assertRaises(ValueError):
            rt.finish(self.plan,self.plan,self.raw.replace(b"M01",b"M02"))

    def test_real_cli_round_trip_and_private_summary(self):
        def cli(*args):
            output=StringIO()
            with redirect_stdout(output):
                code=main(["study",*map(str,args)])
            self.assertEqual(code,0)
            return json.loads(output.getvalue())
        with TemporaryDirectory() as name:
            root=Path(name)
            base=dump(root/"profile.json",self.prev)
            pool=dump(root/"pool.json",self.pool)
            plan=root/"plan.json"
            csv=root/"answers.csv"
            csv.write_bytes(self.raw)
            trained=root/"fit.json"
            report=root/"report.json"
            summary=cli("role-plan",base,"--pool",pool,"--output",plan)
            self.assertNotIn("selected",summary)
            self.assertEqual(json.loads(plan.read_text()),self.plan)
            args=[base,"--pool",pool,"--plan",plan,"--answers",csv]
            result=cli("role-assess",*args,"--output",report)
            self.assertNotIn("observed",result)
            fitted=cli("role-fit",*args,"--output",trained)
            self.assertNotIn("fit",fitted)
            self.assertEqual(fitted["assessment_sha256"],digest(json.loads(report.read_text())))
            self.assertEqual(json.loads(trained.read_text()),self.fitted)
            for path in plan,trained,report:
                self.assertEqual(path.stat().st_mode & 0o077,0)
            q=self.pool["training"]["pairs"][0]
            a,b=(dump(root/f"{k}.json",rt.measurement(q,k,SYNTAX)) for k in ("a","b"))
            pred=cli("predict",trained,a,b)
            self.assertTrue(pred["observed_equation"])
            self.assertFalse(pred["gate_changed"] or pred["call_count"])
            self.assertEqual(cli("role-plan",base,"--pool",pool,"--calibration",trained),self.second)
