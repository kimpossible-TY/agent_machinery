"""The v0.16 reader has no task answer key. Tests use only generated inputs."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from http.client import HTTPConnection
from io import StringIO
import json
import math
from pathlib import Path
import random
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from math_runner.cli import main
from math_runner.study import corpus, paths
from math_runner.study.behavior import collector
from math_runner.study.files import decode, digest, read
from math_runner.study.paths import article, events, sequence


def make(index=1,count=9,goal="define"):
    def block(i):
        key = "p"+str(i)
        return {"id":key,"label":key,"role":"identity","heading":True,
                "items":[["p",f"Statement {index}"],["eq",f"x = {i}+{index}"]],
                "requires":["p"+str(i-1)] if i else []}
    return {"format":article.FORMAT,"id":"example"+str(index),"family":"topic"+str(index),
            "goal":goal,"history":"new_family","title":"A note","blocks":[block(i) for i in range(count)]}


def sample(plan,intervals=None,offset=0):
    n = len(plan["graph"]["nodes"])
    if intervals is None:
        intervals = [view(i,900+offset) for i in range(n)]
    return {"format":events.FORMAT,"plan_sha256":plan["fingerprint"],"origin":"rehearsal",
            "finish":"footer","theme":"light","prior":"new_tab","intervals":intervals,
            "elapsed_ms":sum(v[1] for v in intervals),
            "layouts":[{"width":368,"height":n*600,"boxes":[[600*i,600*i+500] for i in range(n)],
                        "overflow":[]}],"effort":{"mental":None,"visual":None}}


def view(i,ms=900):
    return ["view",ms,0,600*i,500]


def cohort(size,length=9):
    out = []
    for j in range(size):
        plan,_ = paths.materialize(make(j,length))
        out.append((plan,events.assess(plan,sample(plan,offset=j))))
    return out


class Note(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"),"Node required to exercise the reader controls")
    def test_untracked_reload_is_not_a_new_exposure(self):
        plan,html=paths.materialize(make())
        page=html.decode()
        logic=page[page.index("function articleOnly("):page.index("function add(")]
        buttons=page[page.index("$('start').onclick="):page.index("$('stop').onclick=")]
        script="""
const ui={}, $=id=>ui[id]??={};
const plan={fingerprint:"example"},document={hidden:false},labels={},rehearsal=true;
let mode="intro",record=null,timer=null,pending=null,encodedLayouts=[],first,clock,blurred;
let nav="navigate", storage=new Map();
const performance={getEntriesByType:()=>[{type:nav}]};
const sessionStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)};
const clearBackup=()=>{},show=()=>{},now=()=>0,snapshot=()=>{},tick=()=>{},setInterval=()=>0;
const matchMedia=()=>({matches:false});
""" + logic + buttons + """
$('free').onclick();
if(record || storage.size) throw Error("Untracked reading stored a record");
function read(type) {
  mode="intro";nav=type;record=null;
  $('start').onclick();
  return record.prior;
}
const reload=read("reload");
storage.clear();
const back=read("back_forward");
storage.clear();
console.log(JSON.stringify([reload,back,read("navigate"),read("navigate")]));
"""
        result=subprocess.run(["node","-"],input=script,text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        priors=json.loads(result.stdout)
        self.assertEqual(priors,["unknown","unknown","new_tab","seen"])
        for prior in priors:
            report=events.assess(plan,{**sample(plan),"prior":prior})
            self.assertEqual("earlier_or_uncertain_exposure" in report["exclusions_from_model"],
                             prior!="new_tab")

    def test_one_continuous_article_no_tasks(self):
        plan,html = paths.materialize()
        again,second = paths.materialize()
        self.assertEqual((plan,html),(again,second))
        self.assertEqual(plan["required_questions"],0)
        self.assertEqual(plan["article"]["history"],"familiar")
        self.assertEqual(html.count(b"<article"),1)
        self.assertEqual(html.count(b"<section data-block="),len(plan["graph"]["nodes"]))
        self.assertEqual(html.count(b"fetch("),1)
        for token in (b"answer_key",b"pointermove",b"getUserMedia",b"sendBeacon",b"localStorage",
                      b"<iframe",b"Date.now",b"<form ",b"<!--NOTE-->",b"/*PLAN*/"):
            self.assertNotIn(token,html)
        self.assertFalse(plan["gate_changed"] or plan["automatic_promotion"])

    def test_graph_and_math(self):
        graph = article.graph(article.example())
        self.assertIsNone(graph["reader_goal"])
        self.assertEqual(graph["links"][3],[0])
        self.assertEqual(graph["links"][4],[1])
        for edge in graph["source_edges"]:
            self.assertLess(edge["to"],edge["from"])
        for x in (0.,math.pi):
            self.assertTrue(all(abs(y)<1e-12 for y in article.profiles(x)))
        first,heat,wave = article.profiles(math.pi/2)
        self.assertAlmostEqual(first,2/3)
        self.assertAlmostEqual(heat,math.exp(-math.pi/3)-math.exp(-3*math.pi)/3)
        self.assertAlmostEqual(wave,5/6)
        self.assertEqual(article.figure().count("<polyline"),4)

    def test_external_html_is_inert(self):
        note = make()
        note["title"] = "</h1><img src=x>"
        note["blocks"][1]["items"] = [["p","$x$ </script><script>bad()</script>"],["eq","~z~^{n}<b>"]]
        _,html = paths.materialize(note)
        self.assertEqual(html.count(b"<script>"),1)
        self.assertNotIn(b"<img src=x>",html)
        self.assertIn(b"<sup>n</sup>&lt;b&gt;",html)

    def test_graph_rejects_cycles_reused_nodes_and_false_links(self):
        for key,bad in (("id","p0"),("requires",["p1"]),("requires",["p0","p0"]),
                        ("requires",["p2"]),("requires",["missing"]),("role","attention"),
                        ("heading",1),("items",[["tail","missing"]]),("items",[["ref","p4","bad"]]),
                        ("items",[["p","$x"]]),("items",[["p","line\nsplit"]]),
                        ("items",[["eq","~x"]]),("items",[["figure","heat-wave"]])):
            note = make()
            note["blocks"][1][key] = bad
            with self.subTest(key=key,value=bad),self.assertRaises(ValueError):
                article.graph(note)

    def test_text_identity_ignores_topic_title_ids_and_emphasis(self):
        a = make()
        b = deepcopy(a)
        b.update(family="another",title="other",goal=None,history="unknown")
        b["blocks"][0]["items"][0][1] = "$~Statement~$  1"
        self.assertEqual(article.graph(a)["content_sha256"],article.graph(b)["content_sha256"])
        self.assertNotEqual(paths.materialize(a)[0]["fingerprint"],paths.materialize(b)[0]["fingerprint"])


class Windows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan,_ = paths.materialize()

    def score(self,rows):
        return events.assess(self.plan,sample(self.plan,rows))

    def test_backward_reappearance_can_be_a_dependency(self):
        r = self.score([view(0),["move",270],view(3),["move",260],view(0)])
        self.assertEqual(r["metrics"]["dependency_returns"],1)
        self.assertEqual(r["metrics"]["reentries"],1)
        self.assertEqual(r["metrics"]["upward_moves"],1)
        self.assertEqual(r["metrics"]["upward_viewports"],3.6)
        self.assertEqual(r["blocks"][0]["returns_with_link"],1)
        self.assertEqual(r["blocks_observed"],2)
        self.assertEqual(r["ledger_ms"]["move"],530)
        self.assertEqual(r["transitions"][-1]["previous_direction"],"forward")
        edge = next(k for k in r["edge_exposures"] if (k["from"],k["to"])==(3,0))
        self.assertEqual(edge["page_gaps"][0]["gap_css"],1300)
        self.assertEqual(edge["returns"],1)
        self.assertIsNone(r["effort"]["mental"])

    def test_backward_unseen_is_not_a_return(self):
        r = self.score([view(3),view(0)])
        self.assertEqual(r["metrics"]["upward_moves"],1)
        self.assertEqual(r["metrics"]["dependency_returns"],0)
        self.assertFalse(r["transitions"][0]["reentry"])
        self.assertTrue(r["transitions"][0]["dependency"])

    def test_panel_pause_not_multiple_visits(self):
        r = self.score([view(3),["reference",222,3,0],["panel",678,3,0],["away",3400],
                        ["panel",314,3,0],view(0)])
        self.assertEqual(r["metrics"]["reference_opens"],1)
        self.assertEqual(r["metrics"]["panel_ms"],1214)
        self.assertEqual(r["references"][0]["open_ms"],1214)
        self.assertEqual(r["metrics"]["dependency_returns"],0)
        self.assertEqual(r["episodes"],2)
        self.assertIsNone(r["metrics"]["upward_viewports"])

    def test_breaks_cannot_create_fake_motion(self):
        for name in events.BREAKS:
            with self.subTest(kind=name):
                r = self.score([view(4),[name,1200],view(1)])
                self.assertEqual(r["episodes"],2)
                self.assertFalse(r["transitions"] or r["movements"])
                self.assertEqual(r["ledger_ms"][name],1200)

    def test_layout_boundary_survives_an_unqualified_window(self):
        raw = sample(self.plan,[view(3),["view",110,1,170,500],view(1)])
        raw["layouts"].append({**raw["layouts"][0],"width":691})
        r = events.assess(self.plan,raw)
        self.assertEqual(r["episodes"],2)
        self.assertEqual(r["ledger_ms"]["fleeting"],110)
        self.assertFalse(r["movements"])

    def test_idle_and_uncertainty_are_not_effort(self):
        r = self.score([view(0,60000),view(2)])
        self.assertEqual(r["ledger_ms"]["uncertain_tail"],15000)
        self.assertEqual(r["metrics"]["settled_ms"],45900)
        self.assertFalse(r["transitions"])
        self.assertEqual(r["sensitivity"]["shorter_cap"]["settled_ms"],20900)
        self.assertEqual(r["sensitivity"]["longer_cap"]["settled_ms"],60900)
        self.assertFalse(r["cognitive_state_inferred"] or r["gaze_observed"])

    def test_overlapping_windows_are_not_a_subjective_time_budget(self):
        r = self.score([["view",2000,0,0,1100]])
        self.assertEqual(sum(b["visible_ms"] for b in r["blocks"]),4000)
        self.assertEqual(r["metrics"]["settled_ms"],2000)
        e = r["edge_exposures"][0]
        self.assertEqual(e["joint_ms"],2000)
        self.assertIsNone(e["explicit_opens"])
        self.assertIsNone(r["edge_exposures"][-1]["joint_ms"])
        self.assertIsNone(r["reader_goal"])

    def test_small_jitter_and_slow_scroll(self):
        r = self.score([view(0),["view",600,0,30,500],["view",600,0,108,500],
                        ["view",600,0,147,500],view(1)])
        self.assertEqual(len(r["movements"]),2)
        self.assertEqual(len(r["transitions"]),1)
        self.assertEqual(r["metrics"]["upward_viewports"],0)
        self.assertEqual(r["transitions"][0]["from"],0)

    def test_no_observation_and_short_read(self):
        r = self.score([["away",1000],view(0,350)])
        self.assertEqual(r["blocks_observed"],0)
        self.assertEqual(r["sensitivity"]["shorter_stops"]["blocks_observed"],1)
        self.assertIsNone(r["metrics"]["typical_window_ms"])
        self.assertIn("no_transition",r["exclusions_from_model"])
        self.assertFalse(r["transitions"])

    def test_cropped_math_suppresses_model(self):
        raw = sample(self.plan)
        raw["layouts"][0]["overflow"] = [1]
        r = events.assess(self.plan,raw)
        self.assertIn("overflow",r["exclusions_from_model"])
        self.assertEqual(r["ledger_ms"]["clipped"],900)
        self.assertIn("space",r["not_observed"])

    def test_protocol_rejects_unrelated_and_identifying_data(self):
        for key,value in (("format","math-reading-v1"),("user","private"),("ip","127.0.0.1"),
                          ("gaze",[]),("answers",{}),("plan_sha256","fake"),("elapsed_ms",True),
                          ("origin","observer"),("finish","timeout"),("prior","unknown_reader"),
                          ("theme","colors"),("effort",{"mental":True,"visual":None})):
            with self.subTest(key=key),self.assertRaises(ValueError):
                events.validate(self.plan,{**sample(self.plan),key:value})

    def test_invalid_events_rejected(self):
        for intervals in ([],[view(0),view(0)],[view(0,0)],[[1,10]],[["click",420]],
                         [["view",500,0,5394,7]],[["view",700,False,0,1]],
                         [["view",900,1,0,500]],[["move",123,10]],
                         [["reference",620,0,0]],[["reference",210,4,0]],
                         [["panel",1400,3,0]],[["reference",14,3,0],["panel",600,4,1]],
                         [["reference",14,3,0],view(3),["panel",600,3,0]],
                         [["gap",events.LIMITS["max_ms"]+1]]):
            with self.subTest(intervals=intervals),self.assertRaises(ValueError):
                self.score(intervals)

    def test_geometry_and_time_conservation(self):
        original = sample(self.plan)
        for key,value in (("width",10),("height",500),("overflow",[1,1]),
                          ("overflow",[-1]),("boxes",[[0,600]]*9)):
            raw = deepcopy(original)
            raw["layouts"][0][key] = value
            with self.subTest(key=key),self.assertRaises(ValueError):
                events.validate(self.plan,raw)
        with self.assertRaises(ValueError):
            events.validate(self.plan,{**original,"elapsed_ms":original["elapsed_ms"]+1})

    def test_randomized_ledgers(self):
        rng = random.Random(116)
        for _ in range(100):
            rows = []
            for j in range(rng.randint(5,40)):
                rows.extend([view(rng.randrange(9),rng.randint(1,68000)),
                             [rng.choice((*events.BREAKS,"move")),rng.randrange(1,2200)]])
            r = self.score(rows)
            self.assertEqual(sum(r["ledger_ms"].values()),r["elapsed_ms"])
            for t in r["transitions"]:
                self.assertGreater((t["to"]-t["from"])*t["delta_css"],0)
                self.assertTrue(all(z[0] in ("move","view") for z in rows[t["start_event"]:t["end_event"]]))
            self.assertEqual(sum(b["returns_with_link"] for b in r["blocks"]),r["metrics"]["dependency_returns"])


class Conditions(unittest.TestCase):
    def test_gate_does_not_call_training_code(self):
        with patch.object(sequence,"_train",side_effect=AssertionError("unexpected fit")):
            for n,k in ((1,9),(7,16),(8,8)):
                report = sequence.evaluate(cohort(n,k))
                self.assertEqual(report["status"],"descriptive_only")
                self.assertIsNone(report["macro"])
                self.assertTrue(report["shortfall"])
                self.assertEqual(report["fitted_folds"],0)
            imbalanced = cohort(8,3)
            large,_ = paths.materialize(make(9,60))
            imbalanced.append((large,events.assess(large,sample(large))))
            result = sequence.evaluate(imbalanced)
            self.assertEqual(result["shortfall"],{"min_train_steps":32})

    def test_gates_holdout_and_normalization(self):
        pairs = cohort(8)
        r = sequence.evaluate(pairs)
        self.assertEqual(r["fitted_folds"],8)
        self.assertEqual(r["status"],"simulation_only")
        self.assertEqual(r["macro"]["order"]["top1"],1)
        self.assertFalse(r["automatic_promotion"])
        for f in r["folds"]:
            self.assertNotIn(f["family"],f["train_families"])
            self.assertEqual((f["train_steps"],f["held_steps"]),(56,8))
        for table in ({},sequence._train([(p["graph"],r["transitions"]) for p,r in pairs])):
            graph = make(7)
            built = article.graph(graph)
            for i in range(9):
                ps = sequence.predict(table,built,{"from":i,"previous_direction":"forward","source_ms":1400})
                for dist in ps.values():
                    self.assertAlmostEqual(sum(dist.values()),1)
                    self.assertTrue(all(x>0 for x in dist.values()))
                    self.assertNotIn(i,dist)
                    self.assertEqual(len(dist),8)

    def test_duplicate_members_do_not_change_support(self):
        pairs = cohort(8)
        with self.assertRaises(ValueError):
            sequence.evaluate([*pairs,pairs[0]])
        p,_ = paths.materialize(make(10))
        r = events.assess(p,sample(p,offset=1))
        result = sequence.evaluate([*pairs,(p,r)])
        self.assertEqual(result["eligible_families"],7)
        self.assertIn("repeated_trajectory",result["receipts"][1]["exclusions"])
        duplicate = make(1)
        duplicate.update(family="alias",id="alias")
        q,_ = paths.materialize(duplicate)
        result = sequence.evaluate([*pairs,(q,events.assess(q,sample(q,offset=20)))])
        self.assertIn("repeated_content",result["receipts"][-1]["exclusions"])
        dup_family = make(100)
        dup_family["family"] = "topic1"
        q,_ = paths.materialize(dup_family)
        result = sequence.evaluate([*pairs,(q,events.assess(q,sample(q,offset=21)))])
        self.assertIn("multiple_family_exposures",result["receipts"][-1]["exclusions"])

    def test_no_held_destination_leakage(self):
        pairs = cohort(8)
        a = sequence.evaluate(pairs)
        p = pairs[0][0]
        rows = [view(j,1100) for j in [0,1,2,1,4,3,6,7,8]]
        b = sequence.evaluate([(p,events.assess(p,sample(p,rows))),*pairs[1:]])
        before,after = a["folds"][0],b["folds"][0]
        self.assertEqual(before["train_table_sha256"],after["train_table_sha256"])
        self.assertNotEqual(before["scores"],after["scores"])
        self.assertEqual(after["predictions"][2]["top"],before["predictions"][2]["top"])

    def test_no_effort_or_future_features(self):
        pairs = cohort(8)
        tables = sequence._train([(p["graph"],r["transitions"]) for p,r in pairs])
        p,r = pairs[0]
        t = r["transitions"][3]
        masked = {k:t[k] for k in ("source_ms","from","previous_direction")}
        self.assertEqual(sequence.predict(tables,p["graph"],t),sequence.predict(tables,p["graph"],masked))
        raw = sample(p)
        raw["effort"] = {"mental":"high","visual":"low"}
        self.assertEqual(sequence.evaluate(pairs)["folds"],
                         sequence.evaluate([(p,events.assess(p,raw)),*pairs[1:]])["folds"])
        self.assertEqual(sequence.evaluate(pairs)["macro"],sequence.evaluate(pairs[::-1])["macro"])

    def test_rehearsals_cannot_become_user_evidence(self):
        rows = cohort(3)
        a,b = rows[0]
        record = {**sample(a),"origin":"reader","prior":"seen","finish":"toolbar"}
        report = events.assess(a,record)
        self.assertEqual(report["exclusions_from_model"],["earlier_or_uncertain_exposure","early_stop"])
        with self.assertRaises(ValueError):
            sequence.evaluate([(a,report),*rows[1:]])
        self.assertEqual(sequence.evaluate([(a,report)])["eligible_families"],0)
        self.assertNotEqual(report["effort_source"],b["effort_source"])
        familiar,html = paths.materialize()
        answer = events.assess(familiar,sample(familiar))
        self.assertIn("familiar_or_unknown_family",answer["exclusions_from_model"])

    def test_duration_affects_only_augmented_model(self):
        p,_ = paths.materialize(make())
        rows = [view(i,8500 if i==3 else 600) for i in ([1,2,3,2]*5)]
        r = events.assess(p,sample(p,rows))
        tables = sequence._train([(p["graph"],r["transitions"])])
        step = {"from":3,"source_ms":1000,"previous_direction":"forward"}
        a = sequence.predict(tables,p["graph"],step)
        b = sequence.predict(tables,p["graph"],{**step,"source_ms":8000})
        self.assertEqual(a["order"],b["order"])
        self.assertEqual(a["context"],b["context"])
        self.assertGreater(b["duration"][2],a["duration"][2])


def call(*args,code=0):
    buf,err = StringIO(),StringIO()
    with redirect_stdout(buf), redirect_stderr(err):
        rc = main(["study",*map(str,args),"--json"])
    if rc!=code:
        raise AssertionError((rc,buf.getvalue()[:240],err.getvalue()[:240]))
    return json.loads(buf.getvalue())


class PrivateCommands(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name).resolve()
        self.home = directory/"only"/"state"
        self.home.mkdir(parents=True)
        config = patch.object(corpus,"VALIDATION",directory)
        config.start()
        self.addCleanup(config.stop)
        self.folder = self.home/"note"
        self.build = call("path-plan","--run",self.folder,"--replay")
        self.pin = self.build["run_sha256"]
        self.plan,self.html = paths.restore(self.folder,self.pin)
        self.raw = sample(self.plan)
        self.trace = self.home/"events.json"
        self.trace.write_text(json.dumps(self.raw))
        self.bind = ["--run",self.folder,"--expect-run-sha256",self.pin]
        self.output = self.home/"scored.json"
        self.args = ["path-score",*self.bind,"--events",self.trace,"--output",self.output]
        self.batch = self.home/"batch.json"
        self.row = {"run":"note","plan_sha256":self.pin,"events":"events.json","events_sha256":digest(self.raw)}

    def test_score_is_immutable_private_and_pinned(self):
        call(*self.args,code=2)
        self.assertFalse(self.output.exists())
        r = call(*self.args,"--rehearsal")
        self.assertEqual(r["fingerprint"],digest(events.assess(self.plan,self.raw)))
        self.assertEqual(self.output.stat().st_mode & 0o777,0o600)
        self.assertEqual((self.folder/"reader.html").stat().st_mode & 0o777,0o600)
        self.assertEqual(self.folder.stat().st_mode & 0o777,0o700)
        call(*self.args,"--rehearsal",code=2)
        call("path-plan","--run",self.folder,code=2)
        self.assertNotIn("intervals",r)
        self.assertEqual(self.build["reader_sha256"],digest(self.html))

    def test_changed_templates_policies_and_broken_utf8(self):
        with self.assertRaises(ValueError):
            paths.restore(self.folder,"0"*64)
        with patch.dict(sequence.POLICY,{"min_families":1}):
            call(*self.args,"--rehearsal",code=2)
        (self.folder/"reader.html").write_bytes(self.html+b" ")
        call(*self.args,"--rehearsal",code=2)
        (self.folder/"reader.html").write_bytes(self.html)
        self.trace.write_bytes(b"\x80")
        call(*self.args,"--rehearsal",code=2)
        self.assertFalse(self.output.exists())

    def test_paths_and_links(self):
        call("path-plan","--run",self.home.parent/"bad",code=2)
        call(*self.args[:-1],self.home.parent/"bad","--rehearsal",code=2)
        extra = self.home/"alias.json"
        extra.symlink_to(self.trace)
        call("path-score",*self.bind,"--events",extra,"--output",self.output,"--rehearsal",code=2)
        call("path-plan","--run",self.home/"fresh","--input",extra,code=2)
        self.assertFalse(self.output.exists())
        entry = self.home/"article.json"
        entry.write_text(json.dumps(make()))
        new = call("path-plan","--run",self.home/"new","--input",entry)
        self.assertNotEqual(new["run_sha256"],self.pin)

    def test_manifest_recomputes_all_inputs(self):
        args = ["path-evaluate","--input",self.batch,"--output",self.output]
        for bad in ({**self.row,"run":"../state/note"},{**self.row,"events_sha256":"a"*64},
                    {**self.row,"events":str(self.trace)},{**self.row,"plan_sha256":"0"*64}):
            self.batch.write_text(json.dumps({"format":paths.MANIFEST,"sessions":[bad]}))
            call(*args,"--rehearsal",code=2)
        self.batch.write_text(json.dumps({"format":paths.MANIFEST,"sessions":[self.row]}))
        call(*args,code=2)
        self.assertFalse(self.output.exists())
        result = call(*args,"--rehearsal")
        self.assertEqual(result["status"],"descriptive_only")
        self.assertEqual(result["fitted_folds"],0)
        self.assertEqual(decode(read(self.output))["origin"],"rehearsal")

    def test_loopback_receipt_checks_origin_and_rejects_extra_data(self):
        with collector.Collector(self.plan,self.html,self.output,True,
                                 check_session=events.check_session) as server:
            def send(data,origin,method="POST"):
                worker = Thread(target=server.handle_request,daemon=True)
                worker.start()
                conn = HTTPConnection(server.host,timeout=2)
                try:
                    conn.request(method,server.route,json.dumps(data) if data else None,
                                 headers={"Origin":origin,"Content-Type":"application/json"})
                    resp = conn.getresponse()
                    return resp.status,resp.read()
                finally:
                    conn.close()
                    worker.join(2)
            me = "http://"+server.host
            self.assertEqual(send(None,me,"GET"),(200,self.html))
            self.assertFalse(self.output.exists())
            self.assertEqual(send(self.raw,"null")[0],403)
            self.assertEqual(send({**self.raw,"origin":"reader"},me)[0],422)
            self.assertEqual(send({**self.raw,"device_id":"ignore"},me)[0],422)
            self.assertEqual(send({**self.raw,"elapsed_ms":1},me)[0],422)
            self.assertFalse(self.output.exists())
            self.assertEqual(send(self.raw,me)[0],200)
            self.assertEqual(send(self.raw,me)[0],403)
            self.assertEqual(decode(read(self.output)),self.raw)
            self.assertEqual(server.saved["exposed"],9)

    def test_collection_is_opt_in_and_time_limited(self):
        with patch.object(collector,"tailnet",side_effect=AssertionError("unexpected Tailnet access")):
            for t in (0,3601):
                call("path-collect",*self.bind,"--seconds",t,
                     "--output",self.output,"--tailnet-iphone",code=2)
            call(*self.args,"--rehearsal")


class DisplayRevisions(unittest.TestCase):
    def test_archived_reader_and_scoring_rebuild_exactly(self):
        pilot,original = paths.materialize(pilot=True)
        self.assertEqual(pilot["fingerprint"],"6a135c23da5c54779e999854fa85cb45c5031322b549e502de6658a28268be2b")
        self.assertEqual(digest(original),"6648dc8f50c75068e669beb6bd5b972996ebf43c5d020b38604d89643e3fd75f")
        previous,archived=paths.materialize(previous=True)
        self.assertEqual(previous["fingerprint"],"405b7336fedf6a7886e64a9581ff8653950f566c9f546ec4fa3b61dd41297ae3")
        self.assertEqual(digest(archived),"b7434f7865b8fa635bc1bd08cac1fc3362225b39b220367f3e8390ffa9972152")
        current,page = paths.materialize()
        self.assertNotEqual(current["fingerprint"],previous["fingerprint"])
        self.assertEqual(current["protocol"]["layout"],"balanced_math_v2")
        self.assertNotEqual(current["fingerprint"],pilot["fingerprint"])
        self.assertNotEqual(page,original)
        self.assertEqual(current["graph"],pilot["graph"])
        self.assertEqual(current["limits"],pilot["limits"])
        with self.assertRaises(ValueError):
            events.validate(current,sample(pilot))
        with patch.multiple(paths, PILOT_CORE="0"*64, DEADLINE_CORE="1"*64), self.assertRaises(ValueError):
            paths.materialize(pilot=True)

    def test_wrap_only_changes_formula_spacing(self):
        from html import unescape
        note = make()
        note["title"] = "a = b"
        note["blocks"][1]["items"] = [["p","a = b"],["eq","a = b　⇒　c = d"]]
        old = article.render(note)
        template,new = paths._display("<style></style>",old)
        self.assertIn("text-wrap:balance",template)
        self.assertIn("<p>a = b</p>",new)
        self.assertIn("<h1>a = b</h1>",new)
        self.assertIn("⇒&nbsp;c =&nbsp;d",new)
        self.assertEqual("".join(unescape(new).split()),"".join(unescape(old).split()))
