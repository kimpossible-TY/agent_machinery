"""Online design tests over generated text and fake labels. No personal artifacts."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from math import log1p
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from math_runner.cli import main
from math_runner.study import design_audit as da, design_results as dr, events
from math_runner.study import structure_profile as sp, structure_model as sm
from math_runner.study.files import digest
from math_runner.study.numeric import dot
if __package__:
    from .test_study_roles import sample as role_sample
    from .test_study_structure_profile import SYNTAX, dump, passage
else:
    from test_study_roles import sample as role_sample
    from test_study_structure_profile import SYNTAX, dump, passage


def pool_for(*specs):
    pool = {"format":da.POOL,"pairs":[],"by_passage":{}}
    for topic,a,b in specs:
        points = dict(passage(topic,k) for k in (a,b))
        x,y = points
        pool["pairs"].append({"id":topic,"topic":topic,"a":x,"b":y})
        pool["by_passage"].update(points)
    return pool


def choices(plan,*labels):
    text = "id,choice,reason,seconds\n"
    for q,y in zip(plan["selected"],labels,strict=True):
        text += q["id"]+","+y+",,\n"
    return text.encode()


class GeometryTests(unittest.TestCase):
    def test_three_missing_dimensions_and_repeated_orientation(self):
        axes = [[float(i==j) for j in range(11)] for i in range(11)]
        base = axes[:8]
        for i in (8,9,10):
            before = da.geometry(base)
            z = axes[i]
            self.assertEqual(before["rank"],i)
            self.assertEqual(da.projection(z,before),1)
            base.append(z)
            self.assertEqual(da.projection([-v for v in z],da.geometry(base)),0)
        self.assertEqual(da.geometry(base)["condition_number"],1)
        self.assertEqual(da.geometry([*base,*base])["rank"],11)

    def test_projection_is_basis_invariant_and_symmetric(self):
        u,v = [1.,0.],[0.,1.]
        z = [2.,1.]
        self.assertAlmostEqual(da.projection(z,{"null_space":[u,v]}),
                               da.projection([-2.,-1.],{"null_space":[[.6,.8],[-.8,.6]]}))
        m = da.assess_vector([0.,0.],{"null_space":[u,v]},[u,v],.25,1.)
        self.assertEqual(m["unseen_fraction"],0)
        self.assertEqual(m["local_logdet_gain"],0)

    def test_information_step_matches_direct_inverse(self):
        cov = [[2.,0.],[0.,3.]]
        z = [1.,-2.]
        w = .125
        m = da.assess_vector(z,{"null_space":[[0.,1.]]},cov,.25,.5)
        self.assertAlmostEqual(m["local_logdet_gain"],log1p(w*14))
        self.assertEqual(m["weighted_projection"],2.)
        c = da.precision_step(cov,z,w)
        for i,row in enumerate([[.5+w,-2*w],[-2*w,1/3+4*w]]):
            for j,col in enumerate(zip(*c)):
                self.assertAlmostEqual(dot(row,col),float(i==j))
        self.assertLess(da.assess_vector(z,{"null_space":[]},c,.25,.5)["local_logdet_gain"],
                        m["local_logdet_gain"])

    def test_tie_weight_curvature_and_unused_axes(self):
        d={"terms":["log_tie_weight"],"coefficients":[0.],"covariance":[[.1]],"prior_sd":.75}
        self.assertAlmostEqual(da.curvature(d,[0.]*11),1/6)
        self.assertTrue(all(da._covariance(d)[i][i]==.75**2 for i in range(11)))


class DesignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        train = pool_for(("One","math","words"),("Two","math","words"),
                         ("Sun","math","implicit"),("Sky","math","late"))
        records = {k:v["writing"] for k,v in train["by_passage"].items()}
        pairs = [{**q,"choice":y} for q,y in zip(train["pairs"],("A","B","reject_both","unclear"))]
        indiv = []
        for i,kind in enumerate(("math","words")):
            k,t = passage("Only"+str(i),kind)
            train["by_passage"][k]=t
            indiv.append({"id":str(i),"writing":t["writing"]})
        csv = cls.root/"independent.csv"
        csv.write_text("id,choice\n0,yes\n1,no\n")
        cls.anchor = (dump(cls.root/"key.json",indiv),csv)
        base = events.fit_profile(pairs,records,.75,events.individuals(cls.anchor,records),{})
        base["fit"]["retired"]=[{"id":"Stopped","a":digest(b"unread"),"b":digest(b"blank"),"topic":"Old"}]
        base["fit_sha256"]=digest(base["fit"])
        cls.corpus = {"format":sp.CORPUS,"by_passage":train["by_passage"]}
        cls.profile = sp.profile(base,cls.corpus,cls.anchor)
        cls.pool = pool_for(("Red","math","words"),("Blue","late","math"),
                            ("Pink","math","implicit"),("Tan","math","words"))
        cls.inputs = dict(profile=cls.profile,corpus=cls.corpus,pool=cls.pool)
        cls.plan = da.audit(**cls.inputs)
        cls.csv = choices(cls.plan,"A","동등","둘 다 별로","판단 보류")
        cls.weak = {"answers_sha256":digest(cls.csv),"qualified":{"I01":"A"}}

    def _update(self,**options):
        kwargs = {**self.inputs,"plan":self.plan,"raw":self.csv,"individual":self.anchor,**options}
        return dr.update(**kwargs)

    def test_select_independent_first_then_diminishing_returns(self):
        p = self.plan
        self.assertEqual(da.audit(**self.inputs),p)
        self.assertEqual(p["before"]["rank"],1)
        self.assertEqual(p["if_all_relative"]["rank"],3)
        self.assertEqual([q["rank_gain_if_relative"] for q in p["selected"]],[1,1,0,0])
        self.assertEqual({q["source_id"] for q in p["selected"][:2]},{"Blue","Pink"})
        self.assertLess(p["selected"][-1]["marginal"]["local_logdet_gain"],
                        p["selected"][-1]["initial"]["local_logdet_gain"])
        self.assertEqual(da.audit(**self.inputs,count=2)["selected"],p["selected"][:2])
        for q in p["selected"]:
            a,b = [p["records"][q[k]] for k in ("a","b")]
            pred = sp.predict(self.profile,a,b)["models"]
            for m in sm.MODELS:
                for y,x in pred[m].items():
                    self.assertAlmostEqual(q["models"][m][y],x,places=12)

    def test_assess_only_relative_rows_and_switch_order(self):
        report = dr.assess(self.plan,self.csv,**self.inputs,qualified=self.weak)
        self.assertEqual(report["n_scored"],3)
        self.assertEqual(report["rank_gain"],2)
        self.assertEqual(report["n_qualified"],1)
        self.assertEqual(report["new_design_rows"],2)
        blank = choices(self.plan,"둘 다 별로","판단 보류","A","tie")
        other = dr.assess(self.plan,blank,**self.inputs)
        self.assertEqual(other["new_design_rows"],2)
        self.assertEqual(other["rank_gain"],0)
        self.assertEqual(other["scores"]["v06"]["reject_both"]["observed"],1)
        self.assertFalse(other["gate_changed"] or other["call_count"])

    def test_balance_treats_reversed_sources_and_seeded_choices_consistently(self):
        candidates=pool_for(("Bee","late","math"),("Fox","math","late"),
                            ("Cat","late","math"),("Ant","math","late"))
        for mode in ("training","holdout"):
            args=dict(profile=self.profile,corpus=self.corpus,pool=candidates,purpose=mode,seed=19)
            regular=da.audit(**args)
            balanced=da.audit(**args,balance_order=True)
            self.assertEqual([q["source_id"] for q in regular["selected"]],
                             [q["source_id"] for q in balanced["selected"]])
            self.assertEqual(regular["if_all_relative"]["rank"],balanced["if_all_relative"]["rank"])
            info=balanced["order_report"]
            self.assertFalse(info["one_sided_repeated"])
            self.assertEqual(list(info["by_coordinate"].values()),[{"higher_on_A":2,"higher_on_B":2}])
            self.assertEqual([q["conditional_orientation_probability"] for q in balanced["selected"]],
                             [.5,1.,.5,1.])
            self.assertTrue(all(q["orientation_probability"]==.5 for q in balanced["selected"]))
            dr.replay(balanced,self.profile,self.corpus,candidates)
        with self.assertRaises(ValueError):
            da.audit(**self.inputs,purpose="retest",balance_order=True)

    def test_order_report_detects_lopsided_and_zero_contrasts(self):
        d=[0.]*11
        d[6]=1.
        q={"a":"first","b":"second","delta":d,"models":{"v06":dict(A=.4,B=.2,tie=.2,reject_both=.2)}}
        report=da.order_report([q,q])
        self.assertTrue(report["constant_side_prediction"])
        self.assertEqual(report["one_sided_repeated"],["formula_lag"])
        self.assertFalse(da.order_report([q,da._orient(q,True)])["constant_side_prediction"])
        self.assertEqual(da.order_report([{**q,"delta":[0.]*11}])["by_coordinate"],{})

    def test_weak_choice_remains_relative_and_anchors_do_not_move(self):
        oldhash = digest(self.profile)
        new = self._update(qualified=self.weak)
        self.assertEqual(new["fit"]["models"],self._update()["fit"]["models"])
        self.assertEqual(new["individual_n"],2)
        self.assertEqual(new["fit"]["qualified"],{"I01":"A"})
        self.assertEqual(new["n_retired"],1)
        self.assertEqual(new["fit"]["prior"]["selections"][:4],self.profile["fit"]["prior"]["selections"])
        self.assertEqual(new["previous_sha256"],oldhash)
        self.assertEqual(digest(self.profile),oldhash)
        self.assertEqual(new["fit"]["direction_design"]["rank"],3)
        self.assertEqual(len(new["fit"][da.ADDED]),8)
        self.assertEqual(new["fit"]["models"]["individual"],self.profile["fit"]["models"]["individual"])
        q = self.plan["selected"][0]
        self.assertEqual(sp.predict(new,*(self.plan["records"][q[k]] for k in ("b","a")))["observed_pair"],
                         {"id":"I01","choice":"B","qualified":True})
        for weak in ({**self.weak,"qualified":{"I01":"B"}},{**self.weak,"answers_sha256":oldhash},
                     {**self.weak,"qualified":{"I02":"A"}}):
            with self.assertRaises(ValueError):
                self._update(qualified=weak)

    def test_retire_only_an_explicit_contiguous_suffix(self):
        csv = choices(self.plan,"A","reject_both","","")
        self.assertFalse(dr.assess(self.plan,csv,**self.inputs)["eligible_for_update"])
        for raw,last in ((csv,None),(csv,"I01"),(choices(self.plan,"A","","B",""),"I03")):
            with self.assertRaises(ValueError):
                self._update(raw=raw,close_after=last)
        new = self._update(raw=csv,close_after="I02")
        self.assertEqual(new["n_retired"],3)
        self.assertEqual(new["new_design_rows"],1)
        for q in self.plan["selected"][2:]:
            self.assertNotIn(q["a"],new["fit"]["graphs"])
            self.assertNotIn(q["a"],new["fit"][da.ADDED])
        with self.assertRaises(ValueError):
            da.audit(new,self.corpus,self.pool,prefix="W")

    def test_reverse_retest_counts_agreement_without_retraining(self):
        p = self._update()
        pool = {"format":da.POOL,"by_passage":self.plan["records"],
                "pairs":[{k:q[k] for k in ("topic","id","a","b")} for q in self.plan["selected"]]}
        rev = da.audit(p,self.corpus,pool,purpose="retest",prefix="K")
        by_id = {q["id"]:q for q in self.plan["selected"]}
        for q in rev["selected"]:
            original = by_id[q["source_id"]]
            self.assertEqual((q["a"],q["b"]),(original["b"],original["a"]))
        labels = {"I01":"B","I02":"tie","I03":"reject_both","I04":"A"}
        raw = choices(rev,*(labels[q["source_id"]] for q in rev["selected"]))
        report = dr.assess(rev,raw,profile=p,corpus=self.corpus,pool=pool)
        self.assertEqual(report["agreement"],dict(comparable=3,matched=3,strict_both=1,opposed=0))
        self.assertEqual(report["before"],report["after"])
        with self.assertRaises(ValueError):
            self._update(plan=rev,raw=raw,profile=p,pool=pool)
        bad = deepcopy(pool)
        pair = bad["pairs"][0]
        pair["a"],pair["b"] = pair["b"],pair["a"]
        with self.assertRaises(ValueError):
            da.audit(p,self.corpus,bad,purpose="retest",prefix="K")

    def test_holdout_score_excludes_all_training_and_unknown_responses(self):
        held = da.audit(**self.inputs,purpose="holdout",prefix="L")
        report = dr.assess(held,choices(held,"A","B","tie","unclear"),**self.inputs)
        self.assertEqual(report["n_relative"],3)
        self.assertEqual(report["new_design_rows"],0)
        self.assertEqual(report["before"],report["after"])
        with self.assertRaises(ValueError):
            self._update(plan=held,raw=choices(held,"A","B","tie","unclear"))
        with self.assertRaises(ValueError):
            da.audit(**self.inputs,purpose="holdout",count=2)
        known = pool_for(("One","implicit","late"))
        with self.assertRaises(ValueError):
            da.audit(self.profile,self.corpus,known,purpose="holdout")

    def test_profile_and_pool_replay_reject_rehashed_tampering(self):
        for name in ("delta","models","graph","key","seed","labels"):
            plan,pool = deepcopy(self.plan),deepcopy(self.pool)
            rec = plan["selected"][0]
            if name=="delta":
                rec["delta"][0]+=1
            elif name=="models":
                rec["models"]["v06"]=dict(A=.5,B=.25,tie=.125,reject_both=.125)
            elif name=="graph":
                pool["by_passage"][rec["a"]]["structure"]["signals"]["formula_lag"]=.5
            elif name=="key":
                rec["a"],rec["b"]=rec["b"],rec["a"]
            elif name=="seed":
                plan["seed"]=1111
            else:
                pool["pairs"][0]["answer"]="B"
            plan["plan_sha256"]=digest({k:v for k,v in plan.items() if k!="plan_sha256"})
            with self.subTest(name=name),self.assertRaises(ValueError):
                dr.assess(plan,self.csv,profile=self.profile,corpus=self.corpus,pool=pool)
        with self.assertRaises(ValueError):
            self._update(individual=None)
        with self.assertRaises(ValueError):
            self._update(raw=self.csv.replace(b"I02",b"I03"))

    def test_reject_duplicate_or_overlapping_evidence_and_malformed_counts(self):
        for options in ({"count":True},{"count":5},{"seed":.5},{"prefix":"One!"},
                        {"purpose":"other"},{"count":0}):
            with self.assertRaises(ValueError):
                da.audit(**self.inputs,**options)
        conflict = deepcopy(self.pool)
        conflict["pairs"].append({**conflict["pairs"][0],"id":"other"})
        for data in (conflict,pool_for(("One","math","words")),pool_for(("Only0","math","implicit"))):
            with self.assertRaises(ValueError):
                da.audit(self.profile,self.corpus,data)
        with self.assertRaises(ValueError):
            da.audit(self._update(),self.corpus,self.pool,prefix="J")

    def test_two_batches_restore_exact_history_against_the_original_corpus(self):
        first = self._update(qualified=self.weak)
        stage = pool_for(("Next","words","late"))
        p = da.audit(first,self.corpus,stage,prefix="J")
        second = self._update(profile=first,pool=stage,plan=p,raw=choices(p,"B"))
        fit,_,_,_ = da.restore(second,self.corpus)
        self.assertEqual(len(fit["design_rounds"]),2)
        self.assertEqual(first["fit"]["qualified"],fit["qualified"])
        self.assertEqual(first["fit"]["prior"]["selections"],fit["prior"]["selections"][:-1])
        self.assertEqual(first["fit"]["prior"]["retired"],fit["prior"]["retired"])
        self.assertEqual(fit["direction_design"]["rows"],5)
        self.assertEqual(second["fit"]["prior"]["selections"][-1]["id"],"J01")

    def test_design_rejects_an_unreadable_output_before_publication(self):
        from math_runner import study
        from math_runner.study import analysis
        with TemporaryDirectory() as tmp, patch.object(analysis,"DESIGN_FILE_LIMIT",100), \
             patch.object(analysis,"analyze",return_value={"label":"글"*60}):
            path=Path(tmp)/"plan"
            with self.assertRaisesRegex(ValueError,"Design file exceeds"):
                study.run(SimpleNamespace(study_command="design-audit",output=path),None)
            self.assertFalse(path.exists())

    def test_design_loads_its_own_expanded_plan_and_updated_profile(self):
        from math_runner.study.measure import measure

        def run(*parts):
            stream=StringIO()
            with redirect_stdout(stream):
                rc=main(["study",*map(str,parts)])
            self.assertEqual(rc,0,stream.getvalue()[:300])
            return json.loads(stream.getvalue())

        pool={"format":da.POOL,"pairs":[],"by_passage":{}}
        for i in range(40):
            topic=f"Group{i}"
            keys=[]
            for style in (0,1):
                text=f"{topic} variant {style}. "+"The quantity is fixed. "*120+"\n\n$ x = 1 $"
                marker={"source_sha256":digest(text.encode()),"lines":[1,3],"rubric":topic,
                        "context":{"problem_latency":0,"physical_intuition":0},
                        "steps":[{"id":"step","formula":"x = 1" if style else None,
                                  "verbal":None if style else f"{topic} variant {style}."}]}
                item=measure(text,SYNTAX,steps=marker,structure=True)
                keys.append(item["writing"]["passage_sha256"])
                pool["by_passage"][keys[-1]]=item
            pool["pairs"].append({"id":topic,"topic":topic,"a":keys[0],"b":keys[1]})
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            previous=dump(root/"previous",self.profile)
            corpus=dump(root/"corpus",self.corpus)
            source=dump(root/"source",pool)
            plan,answers,updated=root/"plan",root/"answers",root/"updated"
            common=["--corpus",corpus,"--pool",source]
            self.assertLess(source.stat().st_size,8<<20)
            run("design-audit",previous,*common,"--output",plan)
            self.assertGreater(plan.stat().st_size,8<<20)
            saved=json.loads(plan.read_text())
            answers.write_bytes(choices(saved,*(["A","B"]*20)))
            args=[plan,"--answers",answers,"--profile",previous,*common]
            summary=run("design-assess",*args,"--output",root/"result")
            self.assertEqual(summary["scores"]["n"],40)
            run("design-update",*args,"--individual",*self.anchor,"--output",updated)
            q=saved["selected"][0]
            traits=dump(root/"traits",{"format":sp.CORPUS,"by_passage":saved["records"]})
            prediction=run("predict",updated,q["a"],q["b"],"--traits",traits)
            self.assertEqual(prediction["observed_pair"]["choice"],"A")
            self.assertGreater(updated.stat().st_size,8<<20)
            roles=dump(root/"roles",role_sample())
            run("role-plan",updated,"--pool",roles,"--output",root/"role-plan")

    def test_cli_chain_private_summary_and_unchanged_predict(self):
        def run(*parts):
            stream=StringIO()
            with redirect_stdout(stream):
                rc = main(["study",*map(str,parts)])
            self.assertEqual(rc,0)
            return json.loads(stream.getvalue())
        p = dump(self.root/"previous.json",self.profile)
        c = dump(self.root/"corpus.json",self.corpus)
        pool = dump(self.root/"pool.json",self.pool)
        a = self.root/"answers.csv"
        a.write_bytes(self.csv)
        plan = self.root/"plan.json"
        new = self.root/"new.json"
        out = self.root/"report.json"
        common = ["--corpus",c,"--pool",pool]
        bind = [plan,"--answers",a,"--profile",p,*common]
        summary = run("design-audit",p,*common,"--output",plan)
        self.assertEqual(json.loads(plan.read_text()),self.plan)
        self.assertEqual(summary["order_report"],da.order_report(self.plan["selected"]))
        self.assertTrue(run("design-audit",p,*common,"--balance-order")["balance_order"])
        self.assertFalse(set(summary)&{"selected","candidates","records","training_matrix"})
        summary = run("design-assess",*bind,"--output",out)
        self.assertNotIn("observed",summary)
        self.assertEqual(summary["scores"]["n"],3)
        info = run("design-update",*bind,"--individual",*self.anchor,"--output",new)
        self.assertNotIn("fit",info)
        self.assertFalse(info["gate_changed"] or info["call_count"])
        self.assertEqual(info["assessment_sha256"],digest(json.loads(out.read_text())))
        for path in (plan,out,new):
            self.assertEqual(path.stat().st_mode & 0o077,0)
        q=self.plan["selected"][0]
        data = dump(self.root/"updated.json",{"format":sp.CORPUS,"by_passage":self.plan["records"]})
        pred = run("predict",new,q["a"],q["b"],"--traits",data)
        self.assertEqual(pred["observed_pair"]["choice"],"A")
        self.assertFalse(pred["gate_changed"] or pred["call_count"])
