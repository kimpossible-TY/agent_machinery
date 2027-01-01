"""PDF geometry and paired presentation experiments. All choices and pages are synthetic."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from math_runner import _pdf, reader_policy
from math_runner.cli import main
from math_runner.config import MathRunnerConfig
from math_runner.study import measure, visual_search as vs, visual_trials as vt
from math_runner.study.files import digest


CONFIG=MathRunnerConfig.from_env()
SYNTAX=Path(CONFIG.typst_lint_bin).resolve().parent


def cli(*args,code=0):
    stream=StringIO()
    with redirect_stdout(stream):
        rc=main(["study",*map(str,args),"--json"])
    if rc!=code:
        raise AssertionError((rc,stream.getvalue()[:350]))
    return json.loads(stream.getvalue())


def dump(path,obj):
    path.write_text(json.dumps(obj,ensure_ascii=False))
    return path


def fix(obj,key):
    obj[key]=digest({k:v for k,v in obj.items() if k!=key})


class GeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw="앞 문맥이다.\n$ u = x + y. $\nBy symmetry.\n다음 단계.".encode()
        cls.record=measure.measure(cls.raw.decode(),SYNTAX,"2:4",structure=True)

    def setUp(self):
        self.doc=({"sha256":digest(b"pdf"),"pages":[{"width_pt":200.,"height_pt":300.}]*2},[
            [((10.,10.,20.,20.),"𝑥"),((10.,30.,20.,40.),"plus"),
             ((10.,50.,15.,60.),"By"),((15.,50.,20.,60.),"symmetry."),
             ((25.,55.,35.,65.),"y")],
            [((14.,27.,26.,38.),"다음"),((28.,27.,42.,38.),"단계.")]])
        self.first={"id":"one","role":"justification","mode":"mannot_cetz",
                    "term":{"source":"x","marker":"single-x"},"note":"By symmetry."}
        self.markers=[{"tag":"single-x","page":1,"box":[10,10,20,20]}]

    def bind(self,*links):
        return vs.bind(self.raw,self.record,self.doc,list(links),self.markers)

    def run_map(self,bound):
        return vs.inspect(self.raw,self.record,self.doc,bound)

    def test_redacted_index_and_grounded_geometry(self):
        before=self.run_map(None)
        self.assertEqual(before["status"],"unmapped")
        self.assertFalse(before["links"])
        self.assertNotIn("symmetry",str(before))
        m=self.bind(self.first)
        result=self.run_map(m)
        self.assertEqual(result["counts"],{"same_page":1})
        link,=result["links"]
        g=link["geometry"]
        self.assertEqual([g[k] for k in ("dx_pt","dy_pt","center_pt","edge_gap_pt",
                                         "center_page_widths","center_word_heights","intervening_words")],
                         [0,40,40,30,.2,4,1])
        self.assertFalse(result["source_correspondence_verified"] or result["eye_movements_measured"])
        self.assertFalse(result["gate_changed"] or result["call_count"])
        self.assertEqual(link["term"]["source"]["line"],2)
        a,b=m["links"][0]["term"]["source"]
        self.assertEqual(self.raw[a:b],b"x")
        self.assertEqual(link["note"]["word_ids"],[3,4])
        self.assertNotIn("symmetry",str(m)+str(result))
        self.assertEqual(vs.find_words(self.doc[1][0],"x"),[1])

    def test_unmeasured_and_cross_page_are_not_zero_distance(self):
        j=self.raw.index(b"+ y")+2
        second={"id":"two","mode":"bare","role":None,"term":{"source":[j,j+1],"page":1,"words":[5]},"note":None}
        links=self.run_map(self.bind(self.first,second))["links"]
        self.assertEqual(links[0]["geometry"]["competing_terms"],1)
        self.assertIn("check_target_identity",links[0]["geometry"]["advice"])
        self.assertEqual(links[1]["geometry"]["status"],"bare")
        self.assertIsNone(links[1]["geometry"]["center_pt"])
        across={**self.first,"mode":"prose","note":{"source":"다음 단계.","page":2,"words":"auto"}}
        g=self.run_map(self.bind(across))["links"][0]["geometry"]
        self.assertEqual(g["pages_apart"],1)
        self.assertIsNone(g["edge_gap_pt"])
        self.assertIsNone(g["center_pt"])
        self.assertEqual(g["advice"],["review_page_turn"])

    def test_formatting_and_ambiguous_labels(self):
        self.doc[1][0][3]=(self.doc[1][0][3][0],"σ.")
        with self.assertRaises(ValueError):
            self.bind(self.first)
        item={**self.first,"note":{"source":"By symmetry.","visible":"By σ.","page":1,"words":"auto"}}
        report=self.run_map(self.bind(item))
        self.assertEqual(report["links"][0]["note"]["basis"],"reviewed_rendering")
        self.doc[1][0].extend(self.doc[1][0][2:4])
        with self.assertRaisesRegex(ValueError,"unique PDF"):
            self.bind(item)
        item["note"]["words"]=[3,4]
        self.assertEqual(self.bind(item)["links"][0]["note"]["words"],[3,4])

    def test_changed_binding_malformed_bounds_and_bad_scope(self):
        for key,value in (("source_sha256","0"*64),("pdf_sha256","1"*64),("lines",[1,4])):
            with self.subTest(key=key),self.assertRaises(ValueError):
                self.run_map({**self.bind(self.first),key:value})
        for name,change in (("term",{"source":"x","page":2,"box":[1,2,4,10]}),
                            ("term",{"source":"x","page":1,"box":[0,0,float("nan"),13]}),
                            ("term",{"source":"x","page":1,"box":[-1,0,15,13]}),
                            ("term",{"source":"x","page":1,"words":[True]}),
                            ("term",{"source":"x","page":1,"words":[1,1]}),
                            ("term",{"source":"By","page":1,"words":[1]}),
                            ("term",{"source":"x","marker":"unseen"}),
                            ("note",{"source":"앞 문맥이다.","page":1,"words":[3]}),
                            ("note",{"source":"By symmetry.","page":1,"words":[3]}),
                            ("mode","bare"),("role","obvious")):
            with self.subTest(change=change),self.assertRaises(ValueError):
                self.bind({**self.first,name:change})
        with self.assertRaises(ValueError):
            self.bind(self.first,self.first)
        self.markers*=2
        with self.assertRaises(ValueError):
            self.bind(self.first)

    def test_overlap_and_line_grazing(self):
        self.assertTrue(vs._crosses((0,0),(3,3),(1,1,2,2)))
        self.assertFalse(vs._crosses((1,0),(1,5),(1,1,2,2)))
        self.assertFalse(vs._crosses((0,0),(1,1),(1,1,2,2)))
        self.doc[1][0][0]=((10.,10.,20.,53.),"𝑥")
        link={**self.first,"term":{"source":"x","page":1,"words":[1]}}
        g=self.run_map(self.bind(link))["links"][0]["geometry"]
        self.assertTrue(g["overlap"])
        self.assertIn("inspect_overlap",g["advice"])

    def test_cli_does_not_evaluate_source_or_reveal_excerpt(self):
        with TemporaryDirectory() as tmp:
            d=Path(tmp)
            f,p,m=d/"demo.typ",d/"demo.pdf",d/"bound.json"
            f.write_bytes(self.raw)
            p.write_bytes(b"%PDF-mock")
            opts=[f,"--pdf",p,"--lines","2:4"]
            links=dump(d/"links",[self.first])
            markers=dump(d/"markers",self.markers)
            with patch.object(measure,"pdf_document",return_value=self.doc):
                self.assertEqual(cli("measure",*opts,"--visual")["visual_search"]["status"],"unmapped")
                out=cli("bind-visual",*opts,"--links",links,"--markers",markers,"--output",m)
                self.assertEqual(out["n_links"],1)
                self.assertFalse(m.stat().st_mode&0o077)
                info=cli("measure",*opts,"--visual-map",m)
                self.assertEqual(info["visual_search"]["counts"]["same_page"],1)
                self.assertNotIn("symmetry",str(info))
                cli("bind-visual",*opts,"--links",links,"--markers",markers,"--output",m,code=2)
                cli("measure",f,"--visual",code=2)
                f.write_bytes(self.raw+b" Changed.")
                cli("measure",*opts,"--visual-map",m,code=2)

    def test_default_prompt_has_a_visual_rule_and_no_model_weights(self):
        for words in (reader_policy.prompt(),reader_policy.repair_prompt("",None,[(1,1)])):
            self.assertIn("[visual_search]",words)
            self.assertIn("mannot/CeTZ",words)
            self.assertIn("stand alone",words)
            self.assertNotIn("profile.json",words)

    def test_pdf_parser_rejects_nonfinite_geometry(self):
        for xml in (b'<page width="nan" height="1"/>',
                    b'<page width="2" height="1"><word xMin="2" xMax="0" yMin="0" yMax="1"/></page>'):
            with patch.object(_pdf,"run",return_value=b"<root>"+xml+b"</root>"),self.assertRaises(ValueError):
                measure.pdf_document(b"%PDF-1.4")


def pool():
    pairs=(("bare","prose"),("bare","near"),("prose","near"),("near","far"))
    result={"format":vt.POOL}
    for prefix in "OP":
        items=[]
        doc={"format":vs.FORMAT,"status":"reviewed_links","links":[],
             **{k:digest((k+prefix).encode()) for k in ("source_sha256","pdf_sha256","map_sha256")}}
        for i,(x,y) in enumerate(pairs*2,1):
            uid=f"{prefix}{i:02}"
            if prefix=="P":
                x,y=y,x
            items.append({"id":uid,"kind":"direct" if i<=4 else "condition",
                          "task":digest([uid,"task"]),"display":digest([uid,"eq"]),"left":x,"right":y})
            for side,arm in zip("AB",(x,y)):
                bare=arm=="bare"
                term={"page":i,"source":{"sha256":digest([uid])}}
                note={"source":{"sha256":digest([uid,"reason"])},"word_digest":digest([uid,"word"]),"page":i}
                g={"status":"bare" if bare else "same_page","overlap":False,
                   "center_word_heights":{"bare":None,"prose":7+i/10,"near":2.,"far":6.}[arm]}
                doc["links"].append({"id":uid+side,"mode":"mannot_cetz" if arm in ("near","far") else arm,
                                     "role":None if bare else "justification","term":term,
                                     "note":None if bare else note,"geometry":g})
        fix(doc,"measurement_sha256")
        result[prefix]={"items":items,"measurement":doc}
    return result


def replies(prefix,entries):
    return ("id,choice,reason,seconds\n"+"".join(f"{prefix}{n:02},{v},,\n"
            for n,v in enumerate(entries+[""]*(8-len(entries)),1))).encode()


class VisualStudy(unittest.TestCase):
    def test_counterbalanced_holdout_must_use_separate_measured_terms(self):
        p=pool()
        doc=deepcopy(p["O"]["measurement"])
        for link in doc["links"]:
            old=link["id"]
            link["id"]="P"+old[1:-1]+("B" if old.endswith("A") else "A")
        fix(doc,"measurement_sha256")
        p["P"]["measurement"]=doc
        with self.assertRaisesRegex(ValueError,"disjoint measured"):
            vt.plan(p)

    def test_text_tokens_crossing_sentence_boundaries_preserve_scoped_cues(self):
        from math_runner.study.visual_cues import suggest

        for first in ("The boundary term vanishes.", "경계항이 사라진다."):
            part=first.encode()
            prose=part+b" The remaining expression follows."
            raw=prose+b"\n$ f(x) = 0 $"
            graph={"source_sha256":digest(raw),"nodes":[{"kind":"equation","display":True,
                   "evidence":{"start":len(prose)+1,"end":len(raw),"line":2,"end_line":2}}]}
            def cues(words,start,end):
                rows=[{"nearby":[{"target":0}],"evidence":{"start":start,"end":end}}]
                return suggest(raw,[("Text",a,b,False) for a,b in words],graph,{"sentences":rows})["counts"]
            joined=[(0,len(prose))]
            split=[(0,len(part)),(len(part)+1,len(prose))]
            self.assertEqual(cues(split,0,len(part)),{"mark_cancellation":1})
            self.assertEqual(cues(joined,0,len(part)),cues(split,0,len(part)))
            self.assertEqual(cues(joined,len(part)+1,len(prose)),{})

    def test_different_estimands_and_heldout_exclusion(self):
        p=pool()
        a=vt.plan(p)
        self.assertEqual({k:v["rank"] for k,v in a["potential"].items()},{"format_only":4,"distance":6})
        row=a["selected"][3]["delta"]
        self.assertFalse(any(row["format_only"]))
        self.assertTrue(any(row["distance"]))
        raw=replies("O",["A","B","동등","판단 보류","둘 다 별로","A","B","A"])
        profile=vt.finish(a,a,raw,fit=True)
        b=vt.plan(p,profile)
        self.assertEqual(b["purpose"],"holdout")
        self.assertEqual(sum(r["choice"] in vt.RELATIVE for r in profile["observations"]),6)
        for left,right in zip(a["selected"],b["selected"]):
            for key in vt.TERMS:
                self.assertEqual(left["delta"][key],[-v for v in right["delta"][key]])
                flipped=vt.bayes.relative(profile["models"][key],left["delta"][key])["probabilities"]
                self.assertAlmostEqual(flipped["A"],right[key]["B"])
                self.assertAlmostEqual(flipped["tie"],right[key]["tie"])
        raw=replies("P",["A"]*8)
        self.assertEqual(vt.finish(b,b,raw)["new_training_rows"],0)
        with self.assertRaises(ValueError):
            vt.finish(b,b,raw,fit=True)

    def test_close_keeps_unread_rows_and_cannot_release_holdout(self):
        p=pool()
        a=vt.plan(p)
        raw=replies("O",["B","A","둘 다 별로"])
        self.assertFalse(vt.finish(a,a,raw)["eligible_for_update"])
        for stop in ("O02","O05"):
            with self.assertRaises(ValueError):
                vt.finish(a,a,raw,close_after=stop)
        out=vt.finish(a,a,raw,close_after="O03")
        self.assertEqual(out["counts"]["pending"],5)
        self.assertLess(out["relative_design"]["distance"]["rank"],6)
        with self.assertRaisesRegex(ValueError,"diagnostic"):
            vt.plan(p,vt.finish(a,a,raw,close_after="O03",fit=True))
        with self.assertRaises(ValueError):
            vt.finish(a,a,replies("O",["판단 보류"]*8),fit=True)

    def test_changed_assignment_measurement_and_plan(self):
        p=pool()
        a=vt.plan(p)
        for key,value in (("task",p["O"]["items"][0]["task"]),("left","prose")):
            changed=deepcopy(p)
            changed["P"]["items"][1][key]=value
            with self.assertRaises(ValueError):
                vt.plan(changed)
        for key,value in (("note",None),("geometry",{}),("id","missing")):
            q=deepcopy(p)
            doc=q["O"]["measurement"]
            doc["links"][1][key]=value
            fix(doc,"measurement_sha256")
            with self.assertRaises(ValueError):
                vt.plan(q)
        with self.assertRaises(ValueError):
            vt.finish(a,{**a,"prefix":"P"},replies("O",["A"]*8))

    def test_default_direct_cues_are_advisory_and_scoped(self):
        s=("The endpoint conditions remove this term.\n$ u=[x y]_0^1. $\n\n"
           "$ a(b+c) = a b+a c. $\n\n$ a+b=c <=> a=c-b. $")
        notes=reader_policy.inspect_text(s,CONFIG)
        self.assertEqual(reader_policy.scoped(notes,[(1,2)])["counts"],{"mark_cancellation":1})
        self.assertEqual(reader_policy.scoped(notes,[(4,6)])["counts"],{"trace_terms":2})
        words=reader_policy.repair_prompt(s,CONFIG,[(4,4)])
        self.assertIn("L0004 [trace_terms]",words)
        self.assertNotIn("L0002",words)
        for key in ("signed terms","cancelmark","distribution","theme-aware"):
            self.assertIn(key,words)
        for expr in ('$ "a(b+c)=ab+ac" $','// $ a(b+c)=ab+ac. $\n$ y=x. $',
                     '$ cancelmark(a)+cancelmark(-a)=0. $','$ a+b=c <=> a=c+b. $'):
            self.assertFalse(measure.measure(expr,SYNTAX,structure=True)["visual_cues"]["findings"])

    def test_ink_does_not_prove_algebra_and_a_missing_target_cannot_narrow(self):
        from math_runner.study import visual_steps as ops
        g={"origins":["a"],"targets":["b","c"],"ink":"#ffff00","form":"color"}
        step={"kind":"distribute","groups":[g],"candidates":["b","c","d"],"id":"x","basis":None}
        terms={k:{"page":1,"box_pt":[i*10,0,i*10+8,8],
                  "source":{"start":i*10,"end":i*10+3}} for i,k in enumerate("abcd")}
        ops._validate(step,terms)
        for numbers,remaining in (([3,3,3,0],[]),([3,3,0,0],["d"]),([3,3,3,3],["d"]),
                                  ([0,3,3,0],["d"]),([3,3,3,1],["d"])):
            obs={k:{"#ffff00":n} for k,n in zip("abcd",numbers)}
            self.assertEqual(ops._group(g,step,terms,obs)["ambiguous_sites"],remaining)
        for changes in ({"kind":"transpose"},{"basis":"b"},{"candidates":["b","d"]},{"kind":"zero_term"}):
            with self.assertRaises(ValueError):
                ops._validate({**step,**changes},terms)
        terms["a"]["box_pt"]=terms["b"]["box_pt"]
        with self.assertRaises(ValueError):
            ops._validate(step,terms)
        with self.assertRaises(ValueError):
            ops.compare({},{})

    def test_visual_plan_cli_and_stale_data(self):
        with TemporaryDirectory() as folder:
            d=Path(folder)
            pack=dump(d/"data",pool())
            args=["--pool",pack]
            plan=cli("visual-plan",*args)
            self.assertEqual(plan["prefix"],"O")
            ans=d/"answers.csv"
            ans.write_bytes(replies("O",["A"]*8))
            inputs=[*args,"--plan",dump(d/"plan",plan),"--answers",ans]
            self.assertEqual(cli("visual-assess",*inputs)["n_relative"],8)
            result=cli("visual-fit",*inputs,"--output",d/"fit")
            self.assertNotIn("observations",result)
            self.assertEqual(cli("visual-plan",*args,"--calibration",d/"fit")["prefix"],"P")
            cli("visual-compare","--before",pack,"--after",pack,code=2)
