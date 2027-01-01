"""Fake choices over synthetic examples. No dependence on the private experiment."""
from __future__ import annotations

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from math_runner.cli import main
from math_runner.config import MathRunnerConfig
from math_runner.study import discrimination as de, events, event_scores
from math_runner.study import structure_model as model, structure_profile as sp
from math_runner.study.files import digest
from math_runner.study.measure import measure

SYNTAX = Path(MathRunnerConfig.from_env().typst_lint_bin).resolve().parent


def passage(task,style):
    eq = "$ (x+x)'=1+1=2. $"
    words = "The sum of the two derivatives is one plus one."
    body = {"math":eq,"words":words,"late":words+"\n"+eq,"implicit":"Thus the answer is $2$."}[style]
    text = task+". Differentiate $x+x$.\n\n"+body
    marker = {"source_sha256":digest(text.encode()),"lines":[1,len(text.splitlines())],"rubric":task,
              "context":{"problem_latency":0,"physical_intuition":0},
              "steps":[{"id":"step","formula":"1+1" if eq in body else None,
                        "verbal":words if words in body else None}]}
    result = measure(text,SYNTAX,steps=marker,structure=True)
    return result["writing"]["passage_sha256"],result


def dump(path,doc):
    path.write_text(json.dumps(doc))
    return path


class StructureModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        records, selections, pool = {},[],{}
        for i in range(3):
            task = f"Example {i}"
            variants = dict(passage(task,k) for k in ("math","words","late","implicit"))
            pool.update(variants)
            records.update({k:v["writing"] for k,v in variants.items()})
            a,b,c,d = list(variants)
            for j,(x,y,label) in enumerate(((a,b,"A"),(c,d,"reject_both"),(b,d,"tie"),
                                            (c,a,"B"),(a,d,"unclear"))):
                selections.append({"topic":task,"id":f"P{i}{j}","a":x,"b":y,"choice":label})
        key = []
        for i,style in enumerate(("math","words")):
            h,t = passage(f"Individual {i}",style)
            pool[h] = t
            key.append({"id":str(i),"writing":t["writing"]})
        csv = cls.root/"independent.csv"
        csv.write_text("id,choice\n0,yes\n1,no\n")
        cls.individual = (dump(cls.root/"key.json",key),csv)
        anchors = events.individuals(cls.individual,records)
        cls.corpus = {"format":sp.CORPUS,"by_passage":pool}
        cls.answer_hash = digest(b"batch")
        source = {"rounds":[{"answers_sha256":cls.answer_hash,"counts":{"A":1,"B":1,
                              "reject_both":1,"tie":1,"unclear":1,"pending":1}}]}
        old = events.fit_profile(selections,records,.75,anchors,source)
        old["fit"]["retired"] = [{"id":"retired","topic":"Example 2",
                                  "a":digest(b"unread"),"b":digest(b"unused")}]
        old["fit_sha256"] = digest(old["fit"])
        cls.old = old
        cls.label = dump(cls.root/"qualified.json",{"answers_sha256":cls.answer_hash,"qualified":{"P23":"B"}})
        cls.saved = sp.profile(old,cls.corpus,cls.individual,[cls.label])

    def pair(self,idx):
        q = self.old["fit"]["selections"][idx]
        return [self.corpus["by_passage"][q[k]] for k in ("a","b")]

    def test_complementary_failures_are_visible_without_relabeling(self):
        a,b = self.pair(1)
        out = sp.predict(self.saved,a,b)
        c = out["contrast"]
        self.assertEqual(c["same_defect"],0)
        self.assertEqual(c["passage_first"],1)
        self.assertEqual(out["trace"]["A"]["signals"]["formula_lag"],1)
        self.assertEqual(out["trace"]["B"]["signals"]["reconstruction"],1)
        self.assertEqual(out["individual_weight"],.25)
        self.assertEqual(out["observed_pair"]["choice"],"reject_both")
        self.assertIn("pair_already_observed_not_a_holdout",out["warnings"])
        self.assertEqual(out["models"]["v05"],de.predict(self.old,a["writing"],b["writing"])["models"]["v05"])
        self.assertEqual(out["conditional_on_decision"],out["models"]["v06"])

    def test_new_forecasts_are_symmetric_in_every_orientation(self):
        for i in range(5):
            a,b = self.pair(i)
            left = sp.predict(self.saved,a,b)
            right = sp.predict(self.saved,b,a)
            for k in model.MODELS:
                p,q = left["models"][k],right["models"][k]
                event_scores.validate_probs(p)
                for name in de.OUTCOMES:
                    self.assertAlmostEqual(p[name],q[{"A":"B","B":"A"}.get(name,name)],places=12)
            self.assertEqual(left["individual_adoption"]["A"],right["individual_adoption"]["B"])
            self.assertEqual(left["joint_exclusion"],right["joint_exclusion"])

    def test_weak_answer_is_not_an_adoption_and_cannot_leak(self):
        a,b = self.pair(-2)
        self.assertEqual(self.saved["individual_n"],2)
        self.assertEqual(self.saved["n_scored"],12)
        self.assertEqual(self.saved["n_retired"],1)
        self.assertNotIn(digest(b"unread"),self.saved["fit"]["graphs"])
        self.assertEqual(self.saved["fit"]["prior"],self.old["fit"])
        self.assertEqual(sp.predict(self.saved,b,a)["observed_pair"],
                         {"id":"P23","choice":"A","qualified":True})
        other = sp.profile(self.old,self.corpus,self.individual)
        self.assertEqual(self.saved["fit"]["models"],other["fit"]["models"])
        self.assertEqual(self.saved["validation"],other["validation"])
        for uid,choice in (("P03","B"),("P23","A"),("retired","A"),("P24","unclear")):
            rejected = dump(self.root/"invalid.json",{"answers_sha256":self.answer_hash,"qualified":{uid:choice}})
            with self.assertRaises(ValueError):
                sp.profile(self.old,self.corpus,self.individual,[rejected])

    def test_holdout_has_no_topic_overlap_and_reproduces_baseline(self):
        audit = self.saved["validation"]
        self.assertEqual(audit["scores"]["v05"],self.old["validation"]["scores"]["v05"])
        for fold in audit["folds"]:
            self.assertNotIn(fold["held_out"],fold["training_topics"])
            self.assertEqual(fold["n_test"],4)
            self.assertEqual({x["topic"] for x in fold["records"]},{fold["held_out"]})
        self.assertTrue(audit["retrospective"])

    def test_mismatches_fail_before_predictions(self):
        a,b = self.pair(1)
        broken = deepcopy(a)
        broken["structure"] = b["structure"]
        for x,y in [(broken,b),(a,a),(a,self.pair(-1)[0])]:
            with self.assertRaises(ValueError):
                sp.predict(self.saved,x,y)
        changed = deepcopy(self.saved)
        changed["fit"]["models"]["direction"]["coefficients"][0] += 1
        with self.assertRaises(ValueError):
            sp.predict(changed,a,b)
        with self.assertRaises(ValueError):
            sp.profile(self.old,self.corpus)
        with self.assertRaises(ValueError):
            sp.profile(self.old,{"format":sp.CORPUS,"by_passage":{"0"*64:a}},self.individual)

    def test_direction_identifiability_is_not_inferred_from_fitted_weights(self):
        x = model.point(self.pair(1)[0])
        b = {**x,"formula_lag":0.,"restatement":1.}
        axes = model.support([("topic","test","A",x,b)])
        self.assertEqual(axes["rank"],1)
        self.assertFalse(model.diagnose(axes,x,b,.5)["outside_direction_span"])
        isolated = {**x,"formula_lag":0.}
        diag = model.diagnose(axes,x,isolated,.75)
        self.assertTrue(diag["outside_direction_span"])
        self.assertTrue(diag["direction_opposes_cues"])
        self.assertEqual(diag["side_with_no_larger_cues"],"B")

    def test_rehashed_graph_must_still_support_its_signals(self):
        for case in ("edge","coverage","support","probability"):
            sample = deepcopy(self.pair(1)[0])
            graph = sample["structure"]
            if case=="edge":
                graph["edges"][0]["to"] = 100000
            elif case=="coverage":
                graph.pop("coverage")
            elif case=="support":
                graph["findings"] = []
            else:
                graph["signals"]["formula_lag"] = .5
            graph["graph_sha256"] = digest({k:v for k,v in graph.items() if k!="graph_sha256"})
            with self.assertRaises(ValueError):
                model.point(sample)

    def test_no_individual_labels_and_single_event_class(self):
        x,y = (model.point(v) for v in self.pair(0))
        trained = model.fit([("topic","test","A",x,y)],.75,[])
        out = model.forecast(trained,x,y)
        self.assertIsNone(out["individual_adoption"])
        self.assertEqual(out["individual_weight"],0)
        self.assertIsNone(out["joint_exclusion"])
        self.assertEqual(trained["tie"]["mode"],"single_class_intercept_only")
        self.assertEqual(out["models"]["same_defect"],out["models"]["passage_first"])

    def test_cli_files_and_hash_lookup_are_identical(self):
        old = dump(self.root/"v05.json",self.old)
        pool = dump(self.root/"data.json",self.corpus)
        fitted = self.root/"trained.json"
        def command(*parts):
            output = StringIO()
            with redirect_stdout(output):
                code = main(["study",*map(str,parts)])
            self.assertEqual(code,0)
            return json.loads(output.getvalue())
        summary = command("structure-fit",old,"--corpus",pool,"--individual",*self.individual,
                          "--qualified",self.label,"--output",fitted)
        self.assertNotIn("fit",summary)
        self.assertNotIn("validation",summary)
        self.assertEqual(json.loads(fitted.read_text()),self.saved)
        a,b = self.pair(1)
        paths = command("predict",fitted,dump(self.root/"a.json",a),dump(self.root/"b.json",b))
        keys = command("predict",fitted,*(x["writing"]["passage_sha256"] for x in (a,b)),"--traits",pool)
        self.assertEqual(keys,paths)
        self.assertTrue(paths["advisory_only"])
        self.assertFalse(paths["gate_changed"] or paths["call_count"])
