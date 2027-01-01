"""Synthetic, offline checks of direct measurements, Bayesian inference and split discipline."""
from __future__ import annotations

from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from functools import cached_property
from io import StringIO
import json
from math import log
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from math_runner.cli import main
from math_runner.config import MathRunnerConfig
from math_runner.study import corpus, direct, role_trials
from math_runner.study.files import digest
from math_runner.study.personal import records as rr

try:
    import numpy as np
except ImportError:
    np = None
else:
    from math_runner.study.concepts import bottleneck, encoder
    from math_runner.study.personal import forecast as fc, posterior as pp, procedure, scoring

NEEDS_NUMPY = unittest.skipIf(np is None, "Optional statistical study requires NumPy")
SYNTAX = Path(MathRunnerConfig.from_env().typst_lint_bin).resolve().parent


def toy(i):
    rng = np.random.default_rng(i)
    def point(j):
        x = [*rng.uniform(-1, 1, 5), *rng.uniform(0, 1, pp.P-5)]
        x[11] = x[0]**2
        return rr.Point(tuple(x), tuple(rng.uniform(-1, 1, pp.A)), f"{i}-{j}", {}, {})
    y = ("A", "B", "tie", "reject_both", "unclear", "unclear", "A", "yes", "no")[i%9]
    return rr.Row(str(i), f"t{i}", f"g{i}", rr.CONTEXTS[i%5], point(0), None if i%9>=7 else point(1),
                  y, i%9 == 6, "legacy_four" if i%9 == 5 else "five")


def bundle(ids, train=True):
    entries, items = {}, []
    for i in ids:
        topic = f"Difference {i}"
        q = {"topic": topic, "stem": f"Let $u = {i}$. Compute the difference.",
             "equation": f"u - 1 = {i} - 1 = {i-1}.", "position": "before",
             "a": {"role": "bare", "text": None},
             "b": {"role": "justification", "text": "Substitution gives the equality."}}
        item = {"id": f"T{i}", "topic": topic, "family": topic, "context": rr.CONTEXTS[i%3]}
        for arm in ("a", "b"):
            value = role_trials.measurement(q, arm, SYNTAX)
            key = value["writing"]["passage_sha256"]
            entries[key] = value
            item[arm] = key
        if train:
            item.update(choice=("A","B","tie","reject_both")[i%4], qualified=False,
                        partition="calibration" if i>5 else "train", instrument="five")
        items.append(item)
    return {"format": rr.TRAINING if train else rr.QUERIES, "entries": entries, "items": items}


def cli(*args, code=0):
    out = StringIO()
    with redirect_stdout(out):
        rc = main(["study", *map(str, args), "--json"])
    if rc != code:
        raise AssertionError((rc, out.getvalue()[:480]))
    return json.loads(out.getvalue())


class Inputs(unittest.TestCase):
    @cached_property
    def train(self):
        return bundle(range(1, 8))

    @cached_property
    def new(self):
        return bundle((8, 9), False)

    def test_optional_dependency_stays_out_of_general_commands(self):
        subprocess.run([sys.executable, "-B", "-c",
                        "import sys, math_runner.study.personal, math_runner.cli; "
                        "assert 'numpy' not in sys.modules"], check=True)

    def test_evidence_projects_roles_and_density_without_labels(self):
        train, cal = rr.read_bundle(self.train, train=True)
        self.assertEqual((len(train), len(cal)), (5,2))
        self.assertFalse(rr.union(train) & rr.union(cal))
        p = train[0]
        self.assertEqual(p.a.relative[11], p.a.relative[0]**2)
        self.assertEqual(p.contrast()[-2:], (0.,-1.))
        self.assertEqual(p.a.trace["equation"], p.b.trace["equation"])
        self.assertEqual(p.b.trace["arm"], "justification")
        self.assertIn("steps", p.a.trace)
        data = deepcopy(self.train)
        for ent in data["entries"].values():
            del ent["sentence_roles"]
        row = rr.read_bundle(data, train=True)[0][0]
        self.assertFalse(row.a.trace["roles_measured"])
        self.assertEqual(row.contrast()[-2:], (0., 0.))

    def test_validate_passage_signals_roles_and_outcomes(self):
        for edit in ("role","evidence","guess","choice","unknown","weak","clarified","legacy"):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                data = deepcopy(self.train)
                item = data["items"][0]
                pt = data["entries"][item["b"]]
                if edit == "role":
                    del pt["sentence_roles"]
                if edit == "evidence":
                    pt["structure"]["signals"]["formula_lag"] = 0.99
                if edit == "guess":
                    pt["writing"]["scores"]["symbolic_density"] = 0.1
                if edit == "choice":
                    item["choice"] = "yes"
                if edit == "unknown":
                    item["context"] = "expert"
                if edit == "weak":
                    item.update(qualified=True, choice="tie")
                if edit == "clarified":
                    item.update(instrument="clarified_rejection", choice="A")
                if edit == "legacy":
                    item.update(instrument="legacy_four", choice="reject_both")
                rr.read_bundle(data, train=True)

    def test_reverse_pair_ids_and_retired_rows_cannot_be_retrained(self):
        for uid in ("K01", "L03", "N03", "H06", "O02", "p03", "Z02", "t2", ""):
            data = deepcopy(self.train)
            data["items"][0]["id"] = uid
            with self.assertRaises(ValueError):
                rr.read_bundle(data, train=True)
        data = deepcopy(self.train)
        orig = data["items"][0]
        data["items"].append({**orig,"id":"copy","a":orig["b"],"b":orig["a"]})
        with self.assertRaises(ValueError):
            rr.read_bundle(data, train=True)

    def test_no_exposure_or_family_crossing_and_no_answers_in_query(self):
        train, cal = rr.read_bundle(self.train, train=True)
        for field in ("topic","family","id","choice","qualified"):
            data = deepcopy(self.new)
            data["items"][0][field] = {"choice":"A","qualified":False}.get(
                field, self.train["items"][-1].get(field))
            with self.assertRaises(ValueError):
                rr.read_bundle(data, train=False, reserved=rr.union(train+cal))
        for key in train[0].bindings():
            with self.assertRaises(ValueError):
                rr.read_bundle(self.train,train=True,reserved=[key])
        data = deepcopy(self.train)
        data["items"][0]["family"] = cal[-1].family
        with self.assertRaises(ValueError):
            rr.read_bundle(data, train=True)

    def test_explicit_adoption_separate_from_a_vote(self):
        data = deepcopy(self.train)
        item = data["items"][1]
        solo = {k:item[k] for k in ("topic","family","context","id")}
        data["items"][1] = {**solo,"passage":item["a"],"choice":"yes"}
        data["entries"].pop(item["b"])
        train, _ = rr.read_bundle(data, train=True)
        self.assertEqual(rr.counts(train)["individual"], 1)
        for y in ("unclear","A","tie"):
            data["items"][1]["choice"] = y
            with self.assertRaises(ValueError):
                rr.read_bundle(data,train=True)


@NEEDS_NUMPY
class Math(unittest.TestCase):
    def test_complete_gradient_all_events_and_random_effects(self):
        rows = [toy(i) for i in range(45)]
        for by_context in (True,False):
            target = pp.Likelihood(rows,by_context)
            z = np.random.default_rng(472).normal(size=(1,target.width))
            h = 5.e-6
            diff = np.eye(target.width)*h
            values, _ = target.logp_grad(np.concatenate([z+diff,z-diff]))
            exact = target.logp_grad(z)[1][0]
            positive, negative = np.split(values,2)
            np.testing.assert_allclose(exact,(positive-negative)/(2*h),atol=2.e-8,rtol=1.e-7)

    def test_probabilities_match_likelihood_of_every_observation(self):
        z = np.random.default_rng(2).normal(size=(3,len(pp.names(True))))
        for i in range(9):
            r = toy(i)
            target = pp.Likelihood([r])
            p, delta, _, _, solo = target.distribution(z)
            ll = target.logp_grad(z)[0]+.5*np.square(z).sum(1)
            if r.weak:
                expected = pp.sigmoid(delta[:,0]/2)
            elif not r.b:
                expected = solo[:,0] if r.choice=="yes" else 1.-solo[:,0]
            elif r.outcome()=="coarsened":
                expected = p[:,0,3:].sum(1)
            else:
                expected = p[:,0,rr.OUTCOMES.index(r.choice)]
            np.testing.assert_allclose(np.exp(ll),expected,atol=1.e-12)

    def test_probability_symmetry_and_limits(self):
        pairs = [toy(i) for i in range(7)]
        flipped = [replace(r, a=r.b, b=r.a, choice={"A":"B","B":"A"}.get(r.choice, r.choice))
                   for r in pairs]
        z = np.random.default_rng(14).normal(size=(9,len(pp.names(True))))*12.
        target, alt = pp.Likelihood(pairs), pp.Likelihood(flipped)
        p,delta,a,b,_ = target.distribution(z)
        q,d,aa,bb,_ = alt.distribution(z)
        np.testing.assert_allclose(p.sum(2),1.)
        for x,y in ((p,q[:,:,[1,0,2,3,4]]),(a,bb),(b,aa),(delta,-d),
                    *zip(target.logp_grad(z),alt.logp_grad(z),strict=True)):
            np.testing.assert_allclose(x,y,atol=1.e-10)

    def test_qualified_is_only_a_noisier_direction(self):
        r = toy(6)
        z = np.zeros((1,len(pp.names(True))))
        weak = pp.Likelihood([r]).logp_grad(z)[1][0]
        full = pp.Likelihood([replace(r,weak=False)]).logp_grad(z)[1][0]
        np.testing.assert_allclose(weak[:pp.FIXED],0.)
        np.testing.assert_allclose(weak[pp.FIXED:]*2,full[pp.FIXED:])
        self.assertTrue(np.any(weak))
        self.assertTrue(np.any(full[4:pp.FIXED]))

    def test_rejection_can_come_from_two_different_barriers(self):
        z = np.zeros((1,len(pp.names(True))))
        z[:,4] = 2.
        z[:,pp.FIXED-2:pp.FIXED] = -8.
        r = toy(3)
        def with_cost(pt,x,y):
            return replace(pt,adoption=(*(0. for _ in range(pp.A-2)),x,y))
        one = replace(r,a=with_cost(r.a,1.,0.),b=with_cost(r.b,0.,0.))
        both = replace(one,b=with_cost(r.b,0.,1.))
        p = pp.Likelihood([one,both]).distribution(z)[0]
        self.assertLess(p[0,0,3],.15)
        self.assertGreater(p[0,1,3],.8)
        self.assertEqual(p[0,1,4],p[0,0,4])

    def test_context_shrinkage_and_unseen_context_does_not_fit_offsets(self):
        z = np.ones((3,len(pp.names(True))))
        z[:,pp.FIXED+pp.P] = [-120,1,120]
        _,_,w,c,tau,_ = pp.unpack(z,True)
        np.testing.assert_allclose(tau,[0.,.625,1.25],atol=1.e-14)
        np.testing.assert_allclose(c[0],np.tile(w[0],(pp.K,1)))
        data = [replace(toy(i),context="proof") for i in range(6)]
        score = pp.Likelihood(data).logp_grad(z)[1]+z
        offsets = score[:,pp.FIXED+pp.P+1:].reshape(3,pp.K,pp.P)
        np.testing.assert_allclose(np.delete(offsets,1,axis=1),0.)
        self.assertTrue(np.any(offsets[:,1]))
        _,_,w,c,tau,_ = pp.unpack(z[:,:pp.FIXED+pp.P],False)
        np.testing.assert_allclose(c[:,1,:],w)
        np.testing.assert_allclose(tau,0.)

    def test_density_optimum_can_be_outside_or_nonunique(self):
        w = np.zeros((5,pp.P))
        w[:,0] = [1.,-1.,1.,-1.,0.]
        w[:,11] = [-1.,-1.,1.,1.,0.]
        fit = fc.density_profile(w)
        self.assertEqual(fit["interior"],.4)
        self.assertAlmostEqual(fit["conditional_interior"]["mean"],.5)
        for key in ("symbol_endpoint","prose_endpoint","nonunique"):
            self.assertEqual(fit[key],.2)

    def test_replay_and_mixing_diagnostics(self):
        rows = [toy(i) for i in range(20)]
        draws, checks = pp.sample(rows, seed=15, draws=110, warmup=95)
        repeat, info = pp.sample(rows, seed=15, draws=110, warmup=95)
        self.assertEqual(checks, info)
        np.testing.assert_array_equal(draws, repeat)
        self.assertGreater(checks["ess_min"],15)
        self.assertLess(checks["split_rhat_max"],1.1)
        self.assertEqual(checks["energy_errors_over_100"],0)
        with self.assertRaises(ValueError):
            pp.diagnostics(np.ones((4,20,3)),["a","b","c"])
        shifted = np.random.default_rng(10).normal(size=(4,100,1))
        shifted[0] += 10.
        self.assertGreater(pp.diagnostics(shifted,["k"])["split_rhat_max"],2.)

    def test_calibration_weights_families_once_excluding_weak(self):
        raw = np.array([[.1,.2,.3,.1,.3],[.5,.2,.1,.1,.1]])
        ref = fc.calibrate(raw,[toy(0),toy(5)])
        same = fc.calibrate(raw[[0,1,1,0]],[toy(0),toy(5),toy(5),toy(6)])
        self.assertEqual(same["excluded_weak"],1)
        np.testing.assert_allclose(ref["mass"],same["mass"])
        p = fc.calibrated(raw,ref)
        np.testing.assert_allclose(p.sum(1),1.)
        self.assertTrue((p>0).all())
        skip = fc.calibrate(raw,[toy(0),toy(6)])
        self.assertEqual(skip["status"],"insufficient_families")
        np.testing.assert_array_equal(fc.calibrated(raw,skip),raw)


@NEEDS_NUMPY
class Direct(unittest.TestCase):
    def test_observation_dominates_and_missing_is_never_zero(self):
        bits = [[1,1,0,1,0,1],[0,None,1,0,1,None]]
        model = {"coefficients":{"C4":.9,"C9":2.,"C21":3.}}
        with patch.object(encoder,"features",side_effect=AssertionError("blind inference")):
            result = direct.resolve(bits,model)
        self.assertEqual(result["probabilities"],bottleneck.predict(bits,model)["probabilities"])
        self.assertEqual(result["concepts"],bits)
        self.assertEqual(result["contributions"]["C9"],[0.,0.])
        self.assertEqual(result["concept_methods"][1][1],"unknown")
        self.assertEqual(result["concept_methods"][0][-1],"source_span")
        conflict = {"bits":[[0]*6,[1]*6],"uncertainty":{"C9": {"probabilities":[0.,1.]}}}
        resolved = direct.resolve(bits,model,fallback=conflict)
        self.assertEqual(resolved["concepts"][0],bits[0])
        self.assertIsNone(resolved["concepts"][1][-1])
        self.assertEqual(resolved["concept_methods"][1][1],"estimated")
        with self.assertRaises(ValueError):
            direct.resolve([[None]*6,[0]*6],model,fallback=conflict)

    def test_token_probe_calls_only_the_two_position_estimators(self):
        axes = ("C4","C9","C10","C12","C15","C21")
        ranker = {"coefficients":{k:.1 for k in axes}}
        heads = {k: {"shared":{"tasks":["annotation"],"probes":[k]}} for k in axes}
        head = {"pooled":True,"graph":False,"heads":heads}
        model = {"rankers":{"annotation":{"sqrt":ranker}}, "encoders":{"sqrt":head},
                 "pretext":{}, "reserved":{"questions":[]}}
        q = {"questions":[{"id":"X","task":"annotation","query":["x","y"],"options":[["x","y"],["z"]]}]}
        with patch.object(encoder,"features",return_value=[[np.ones((2,2))]]), \
                patch.object(encoder,"_prob",return_value=np.array([.3,.7])) as probe:
            result = direct.probe(q,model)
        self.assertEqual([c.args[1] for c in probe.call_args_list],["C9","C12"])
        row = result["trace"][0]
        self.assertEqual(row["concept_methods"][0],["visible_tokens","estimated","visible_tokens",
                                                      "estimated","visible_tokens","unknown"])
        self.assertEqual(row["estimates"]["use_visible"],row["probabilities"])
        self.assertNotIn("target",row)


@NEEDS_NUMPY
class Scores(unittest.TestCase):
    @staticmethod
    def row(i):
        p = {"A":.4,"B":.2,"tie":.2,"reject_both":.15,"unclear":.05}
        return {"id":str(i),"pair":True,"family":str(i%2),"predictions":{fc.MODEL:p,fc.BASE:dict(
                A=.4,B=.3,tie=.1,reject_both=.2)}, "qualified_predictions":{fc.MODEL:{"A":.51,"B":.49}}}

    def test_weak_and_individual_and_three_different_event_spaces(self):
        rows = [{**self.row(i),"choice":k,"qualified":i==5}
                for i,k in enumerate((*rr.OUTCOMES,"A"))]
        rows.extend([{"family":"single","pair":False,"choice":y,"qualified":False,
                      "predictions":{fc.MODEL:{"yes":.8,"no":.2}}} for y in ("yes","unclear")])
        scores = scoring.summarize(rows)["spaces"]
        for k,n in (("five",5),("decided",4),("relative",3),("direction",2),
                    ("qualified_direction",1),("individual",1)):
            self.assertEqual(scores[k]["models"][fc.MODEL]["n"],n)
        self.assertNotIn(fc.BASE,scores["five"]["models"])
        self.assertIn(fc.BASE,scores["decided"]["models"])
        self.assertAlmostEqual(scores["qualified_direction"]["models"][fc.MODEL]["macro"]["log_loss"],
                               -log(.51))

    def test_absent_event_and_unequal_family_size(self):
        rows = [{**self.row(i),"choice":k,"qualified":False} for i,k in enumerate(("A","tie","A"))]
        entry = scoring.summarize(rows)["spaces"]["five"]["models"][fc.MODEL]
        self.assertAlmostEqual(entry["macro"]["log_loss"],-.5*log(.4*.2))
        self.assertAlmostEqual(entry["questions"]["log_loss"],-log(.4*.4*.2)/3)
        self.assertIsNone(entry["events"]["unclear"]["recall"])
        self.assertEqual(scoring.event({"A":.5,"B":.5},"A")["top1"],.5)

    def test_prefix_stops_before_unread_no_fabricated_deferrals(self):
        pred = [self.row(i) for i in range(3)]
        form = {"format":rr.ANSWERS,"prediction_sha256":"hash",
                "answers":[{"id":"0","choice":"tie","qualified":False}]}
        for invalid in ({},{"closed_after":"2"},{"closed_after":"0","prediction_sha256":"wrong"}):
            with self.assertRaises(ValueError):
                scoring.match(pred,{**form,**invalid},"hash")
        form["closed_after"]="0"
        rows,unread = scoring.match(pred,form,"hash")
        self.assertEqual(unread,["1","2"])
        self.assertEqual(scoring.summarize(rows)["counts"],{"tie":1})
        for invalid in ({"id":"1"},{"qualified":True},{"choice":"yes"}):
            with self.assertRaises(ValueError):
                scoring.match(pred,{**form,"answers":[{**form["answers"][0],**invalid}]},"hash")


@NEEDS_NUMPY
class Commands(unittest.TestCase):
    def test_score_commit_survives_failure_to_publish_requested_copy(self):
        from math_runner import _publish
        from math_runner.study.personal import _publish_score

        record=self.home/".score.json"
        original=_publish.rename_exclusive
        def fail_copy(src,dest,**kwargs):
            if dest==self.output:
                raise OSError("interrupted")
            return original(src,dest,**kwargs)
        with patch.object(_publish,"rename_exclusive",side_effect=fail_copy):
            with self.assertRaisesRegex(OSError,"interrupted"):
                _publish_score(self.output,record,b"first")
        with self.assertRaises(FileExistsError):
            _publish_score(self.output,record,b"another")
        self.assertEqual(record.read_bytes(),b"first")
        self.assertFalse(self.output.exists())

    def test_competing_score_outputs_commit_only_one_decision(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from math_runner.study.personal import _publish_score

        record=self.home/".score.json"
        ready=Barrier(2)
        def score(i):
            path=self.home/f"out-{i}.json"
            ready.wait(timeout=10)
            try:
                _publish_score(path,record,json.dumps({"chosen":i}).encode())
            except FileExistsError:
                return None
            return path
        with ThreadPoolExecutor(2) as pool:
            winner,=[p for p in pool.map(score,(1,2)) if p]
        self.assertEqual(list(self.home.glob("out-*.json")),[winner])
        self.assertEqual(record.read_bytes(),winner.read_bytes())
        self.assertFalse(record.stat().st_mode & 0o077)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root/"v"/"state"
        self.home.mkdir(parents=True)
        config = patch.object(corpus,"VALIDATION",self.root)
        config.start()
        self.addCleanup(config.stop)
        self.hist = self.home/"train.json"
        self.hist.write_text(json.dumps(bundle(range(1,8))))
        self.new = self.home/"new.json"
        self.new.write_text(json.dumps(bundle((8,9),False)))
        self.run = self.home/"model.json"
        self.output = self.home/"frozen.json"

    def test_complete_workflow_lock_tampering_and_read_only_scoring(self):
        fit = cli("preference-fit","--input",self.hist,"--run",self.run,"--replay")
        self.assertTrue(fit["independent_replay"])
        self.assertTrue(fit["advisory_only"])
        self.assertNotIn("samples",fit)
        pin = ["--run",self.run,"--expect-run-sha256",fit["run_sha256"]]
        frozen = self.run.read_bytes()
        m = json.loads(frozen)
        self.assertEqual(m["calibration"][fc.MODEL]["families"],2)
        self.assertIn("no_isolated_defer_event_in_training",m["warnings"])
        self.assertIn("no_individual_decisions",m["warnings"])
        with self.assertRaises(ValueError):
            fc.predict(rr.read_bundle(bundle((1,2)),train=True)[0],m)
        args = ["preference-predict","--input",self.new,"--output",self.output]
        cli(*args,*pin[:-1],"bad",code=2)
        with patch.object(pp,"sample",side_effect=AssertionError("data leakage")):
            f = cli(*args,*pin)
            cli(*args,*pin,code=2)
            self.assertEqual(f["observed"],0)
            predictions = json.loads(self.output.read_bytes())
            rec = predictions["trace"][0]
            util = rec["utility"]
            self.assertAlmostEqual(sum(x["mean"] for x in util["contributions"].values()),
                                   util["delta_A_minus_B"]["mean"])
            self.assertNotIn("choice",rec)
            for p in rec["predictions"].values():
                self.assertAlmostEqual(sum(p.values()),1.)
            answers = {"format":rr.ANSWERS,"prediction_sha256":f["fingerprint"],"closed_after":"T8",
                       "answers":[{"id":"T8","choice":"B","qualified":True}]}
            src, result = self.home/"answers.json", self.home/"score.json"
            src.write_text(json.dumps(answers))
            score = ["preference-score",*pin,"--predictions",self.output,"--answers",src,
                     "--expect-prediction-sha256",f["fingerprint"],"--output",result]
            self.assertEqual(cli(*score)["answered"],1)
            self.assertEqual(json.loads(result.read_bytes())["retired"],["T9"])
            self.assertEqual(frozen,self.run.read_bytes())
            for path in (result,self.run,self.output):
                self.assertEqual(path.stat().st_mode & 0o077,0)
            # A different destination and another copy of the same predictions
            # cannot reopen a task already retired by the first score.
            first=result.read_bytes()
            record=self.home/f".preference-score-{f['fingerprint']}.json"
            self.assertEqual(record.read_bytes(),first)
            duplicate=self.home/"same-predictions.json"
            duplicate.write_bytes(self.output.read_bytes())
            later=self.home/"later.json"
            answers.pop("closed_after")
            answers["answers"].append({"id":"T9","choice":"A","qualified":False})
            src.write_text(json.dumps(answers))
            again=[duplicate if a==self.output else a for a in score[:-1]]
            cli(*again,later,code=2)
            self.assertFalse(later.exists())
            self.assertEqual(result.read_bytes(),first)
            self.assertEqual(self.run.read_bytes(),frozen)
            rec["predictions"][fc.MODEL]["A"] = 1.
            self.output.write_text(json.dumps(predictions))
            cli(*score[:-1],self.home/"retry.json",code=2)
            self.assertFalse((self.home/"retry.json").exists())
            m["samples"][fc.MODEL][0][0] += 1.
            self.run.write_text(json.dumps(m))
            cli(*args[:-1],self.home/"retry.json",*pin,code=2)

    def test_no_public_output_symlinks_or_overwrite(self):
        self.run.symlink_to(self.hist)
        for path in (self.root/"public.json",self.run,self.new):
            cli("preference-fit","--run",path,"--input",self.hist,code=2)
        self.assertFalse((self.root/"public.json").exists())

    def test_reject_failed_chain_before_saving(self):
        with patch.object(pp,"sample",return_value=(None,{"adequate":False})):
            cli("preference-fit","--run",self.run,"--input",self.hist,code=2)
        self.assertFalse(self.run.exists())
