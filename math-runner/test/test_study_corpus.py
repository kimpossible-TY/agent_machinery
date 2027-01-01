"""No personal documents. The only real PDF built here contains one synthetic identity."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from math_runner.cli import main
from math_runner.config import MathRunnerConfig
from math_runner.study import corpus, visual_search
from math_runner.study.corpus import render, splits
from math_runner.study.corpus.bindings import resolve_references
from math_runner.study.corpus.graph import Graph
from math_runner.study.corpus.syntax import INDEXES, Tree, local_file, manifest
from math_runner.study.corpus.verify import verify
from math_runner.study.files import decode, digest, read
from math_runner.study.measure import measure,pdf_document

SYNTAX=Path(MathRunnerConfig.from_env().typst_lint_bin).resolve().parent
DUAL="""#local-scope-annotations(m => [
  $ mark(a, tag: #(m.tag)("hidden-red")) + mark(b, tag: #(m.tag)("hidden-blue"))
    #annot((m.tag)("hidden-blue"))[output term]
    #annot((m.tag)("hidden-red"))[input term] $
])"""


def graph(text):
    t=Tree(text.encode(),SYNTAX)
    if t.issues():
        raise AssertionError(t.issues())
    return Graph({"project":"test","collection":"demo","topic":"example","id":"unit"},t).extract()


class SharedSyntaxAndStorage(unittest.TestCase):
    def test_graph_discourse_reuses_the_parsed_source(self):
        from math_runner import _typst_syntax
        src = "== Test\n\nSince $a = b$, we obtain $a + 1 = b + 1$.\n"
        run = _typst_syntax.run
        with patch.object(_typst_syntax, "run", wraps=run) as calls:
            result = graph(src)
        self.assertEqual(len([call for call in calls.call_args_list
                              if len(call.args) >= 2 and call.args[1] == src.encode()]), 1)
        self.assertEqual(result.legacy["graph_sha256"],
                         measure(src, SYNTAX, structure=True)["structure"]["graph_sha256"])

    def test_local_file_stays_on_open_directory_when_an_ancestor_is_replaced(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "source").mkdir()
            (root / "outside").mkdir()
            (root / "source/chapter.typ").write_bytes(b"trusted")
            (root / "outside/chapter.typ").write_bytes(b"outside")
            open_file = os.open
            swapped = False

            def swap(path, flags, *args, **kwargs):
                nonlocal swapped
                if Path(path).name == "chapter.typ" and not swapped:
                    swapped = True
                    (root / "source").rename(root / "old")
                    (root / "source").symlink_to(root / "outside", target_is_directory=True)
                return open_file(path, flags, *args, **kwargs)

            with patch.object(os, "open", side_effect=swap):
                self.assertEqual(local_file(root, "source/chapter.typ"), b"trusted")
            self.assertTrue(swapped)
            with self.assertRaises(OSError):
                local_file(root, "source/chapter.typ")


def literal(g,node):
    s=g.nodes[node]["span"]
    return g.t.raw[s["start"]:s["end"]].decode()


def load(path):
    return decode(read(path,128<<20))


def save(path,obj):
    path.write_text(json.dumps(obj,ensure_ascii=False))
    return path


def cli(*args,code=0):
    stream=StringIO()
    with redirect_stdout(stream):
        rc=main(["study",*map(str,args),"--json"])
    if rc!=code:
        raise AssertionError((rc,stream.getvalue()[:300]))
    return json.loads(stream.getvalue())


class GraphTests(unittest.TestCase):
    def test_utf8_nested_equations_brace_and_local_footnote(self):
        g=graph("한글 제목\n"+
                "$ underbrace(sum_j x_j, s) + cancelmark((b+c)) #footnote[이유 $z=0$] $")
        self.assertEqual((g.counts["display"],g.counts["nested_equations"],g.counts["inline"]),(1,1,1))
        brace,cancel=g.ops
        self.assertEqual(literal(g,brace["inputs"][0]),"sum_j x_j")
        self.assertEqual(literal(g,brace["outputs"][0]),"s")
        self.assertEqual(literal(g,cancel["inputs"][0]),"(b+c)")
        self.assertEqual(cancel["reason_status"],"candidate")
        self.assertEqual(cancel["mathematical_validity"],"unknown")
        self.assertFalse(cancel["premises"])
        ref,=cancel["reason_candidates"]
        self.assertIn("이유",literal(g,ref))
        self.assertEqual(g.nodes[ref]["span"]["line"],2)
        for k,n in g.nodes.items():
            self.assertEqual(digest(literal(g,k).encode()),n["span"]["sha256"])

    def test_cancelled_pair_and_assumption_stay_unverified(self):
        case=graph("Suppose $x != 0$.\n$ cancel(x)/cancel(x)=1. $")
        pair=case.ops[-1]
        self.assertEqual(pair["kind"],"cancel_factors")
        self.assertEqual(len(set(pair["inputs"])),2)
        self.assertTrue(pair["requires_nonzero"])
        self.assertFalse(pair["premises"])
        self.assertEqual(len(pair["premise_candidates"]),1)
        self.assertEqual(pair["mathematical_validity"],"unknown")
        self.assertEqual(graph("$ cancel(a)-cancel(a)=0. $").ops[-1]["kind"],"opposite_terms")
        self.assertEqual(len(graph("$ cancel(a)-cancel(b)=0. $").ops),2)

    def test_transposition_includes_both_signs_and_distribution_direction(self):
        g=graph("$ a+b=c <=> a=c-b. $\n$ a(b-c)=a b-a c. $\n$ a b-a c=a(b-c). $")
        move,distribute,collect=g.ops
        self.assertEqual([literal(g,k) for k in move["inputs"]+move["outputs"]],["+b","-b"])
        self.assertEqual(move["status"],"candidate")
        self.assertEqual([x["kind"] for x in g.ops],["transpose","distribute","collect"])
        self.assertEqual((len(distribute["inputs"]),len(collect["inputs"])),(1,2))
        places=distribute["inputs"]+distribute["outputs"]
        self.assertEqual(len(set(places)),3)
        self.assertEqual([literal(g,k) for k in places],["a"]*3)
        self.assertTrue(all(x["origin"]=="inferred" for x in g.ops))
        self.assertFalse(graph('$ a+b=c <=> a=c+b. $\n$ "a(b+c)=ab+ac" $').ops)

    def test_two_targets_are_not_swapped_and_inputs_do_not_reveal_tags(self):
        g=graph(DUAL)
        self.assertEqual((g.counts["pairs"],g.counts["multi_pair_equations"]),(2,1))
        self.assertEqual([(literal(g,q),literal(g,term)) for _,q,term in g.examples],
                         [("[output term]","b"),("[input term]","a")])
        item,=splits.samples(g,5)
        self.assertEqual(len(item["tasks"]),2)
        for x,y in item["tasks"]:
            self.assertEqual(set(x),{"query","options"})
            self.assertNotIn("hidden",str(x))
            self.assertNotIn("mark",str(x))
            self.assertEqual(x["options"][y["target_slot"]],[literal(g,y["terms"][y["target_slot"]])])

    def test_mask_suppresses_complete_tag_copies_but_retains_distinct_words(self):
        modified=(DUAL.replace("hidden-red","left test object").replace("hidden-blue","right test object")
                  .replace("input term","left object").replace("output term","right object"))
        faces=splits.samples(graph(modified),5)[0]["tasks"]
        self.assertEqual({tuple(x["query"]) for x,_ in faces},{("left","object"),("right","object")})
        renamed=modified.replace("left test object","a much longer internal name")
        self.assertEqual([x for x,_ in faces],[x for x,_ in splits.samples(graph(renamed),5)[0]["tasks"]])
        copied=modified.replace("[left object]","[left test object]")
        self.assertEqual(len(splits.samples(graph(copied),5)[0]["tasks"]),1)

    def test_identical_queries_with_different_targets_are_retained_only_as_evidence(self):
        g=graph(DUAL.replace("output term","input term"))
        rec={**g.file,"sha256":g.t.sha,"status":"processed","path":"1.typ"}
        split,features,keys=splits.assign([rec],splits.samples(g,1),1)
        self.assertEqual(split["withheld"],{"conflicting_masked_answers":2})
        self.assertEqual(g.counts["pairs"],2)
        self.assertFalse(any(features.values()) or any(keys.values()))

    def test_literal_tags_tuple_ambiguous_mark_and_repeated_caption(self):
        g=graph("$ markrect(x,tag: #<k>) + mark(y,tag: #<j>) #annot((<k>,<j>))[both] $")
        self.assertEqual(len(g.bindings[0]["targets"]),2)
        self.assertEqual(g.counts["pairs"],0)
        self.assertFalse(g.refs)
        repeated=graph("$ mark(x,tag: #<k>) #annot(<k>)[first] #annot(<k>)[second] $")
        self.assertTrue(all(b["shared"] and b["status"]=="specified" for b in repeated.bindings))
        self.assertEqual(repeated.counts["pairs"],0)
        ambiguous=graph("$ mark(x,tag: #<k>) + mark(y,tag: #<k>) #annot(<k>)[one] $")
        self.assertEqual(ambiguous.bindings[0]["status"],"ambiguous")
        self.assertFalse(ambiguous.bindings[0]["targets"])
        self.assertFalse(ambiguous.examples)
        conflict=graph("$ mark(x,tag: #<k>) #annot((<k>,<k>))[both] $")
        self.assertEqual(conflict.bindings[0]["status"],"conflict")

    def test_refs_use_binder_identity_and_global_project(self):
        piece='#local-tag-scope(s => [ $ a=b $ #(s.tag)("repeat") #(s.ref)("repeat") ])'
        g=graph(piece+"\n"+piece+'\n#(s.ref)("repeat")\n$ k $ <g>\n@g @missing')
        rows=resolve_references(g.refs)
        refs=[r for r in rows if r["kind"]=="reference"]
        self.assertEqual([r["status"] for r in refs],
                         ["specified","specified","unknown","specified","unlinked"])
        self.assertNotEqual(refs[0]["target"],refs[1]["target"])
        bad=resolve_references(graph("$ a $ <g>\n$ b $ <g>\n@g").refs)
        self.assertEqual([r["status"] for r in bad],["conflict","conflict","ambiguous"])
        self.assertFalse(bad[-1]["target"])

    def test_let_binding_and_local_function_parameters_shadow_a_scope(self):
        g=graph('''#local-tag-scope(s => [
            #(s.tag)("x")
            #let f(s) = (s.ref)("x")
            #let s = other
            #(s.ref)("x")
        ])''')
        self.assertEqual([r["status"] for r in resolve_references(g.refs)],
                         ["specified","unknown","unknown"])
        self.assertEqual(sum(e["kind"]=="uses_scope" for e in g.edges),1)

    def test_nested_shadow_unbound_dynamic_and_unrelated_equations(self):
        g=graph('''#local-scope-annotations(s => [
            $ mark(x,tag: #(s.tag)("same")) $
            #local-scope-annotations(s => [
                $ #annot((s.tag)("same"))[wrong binder] $
            ])
            $ #annot((s.tag)("same"))[wrong formula] $
            $ #annot((s.tag)(computed))[dynamic] $
        ])''')
        self.assertEqual([b["status"] for b in g.bindings],["unlinked","unlinked","unknown"])
        self.assertFalse(g.examples)

    def test_no_bare_position_or_wrapper_promoted_to_positive_label(self):
        g=graph('''#local-scope-annotations(m => [
            #let wrap(body) = markub(body, tag: (m.tag)("x"))
            $ wrap(u) + mark(v,#(m.tag)("y")) #annot((m.tag)("x"))[one] #annot((m.tag)("y"))[two] $
        ])''')
        self.assertEqual(g.counts["pairs"],0)
        self.assertEqual([literal(g,b["inferred_candidates"][0]) for b in g.bindings],["u","v"])


class DataTests(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir=Path(temp.name).resolve()
        self.root=self.dir/"study"
        self.dest=self.dir/"validation/case/state/run"
        self.paths=[]
        for i,(_,project,index,_) in enumerate(INDEXES):
            idx=self.root/project/index
            idx.parent.mkdir(parents=True,exist_ok=True)
            idx.write_text(f'// #include "9-decoy.typ"\n#include "{i}.typ"\n')
            f=idx.with_name(f"{i}.typ")
            f.write_text(["한글 원본\n$ x+y=z. $",DUAL,"$ u+v=w. $","$ p+q=r. $"][i])
            self.paths.append(f)

    def test_order_backup_duplicate_bad_input_symlink_and_no_evaluation(self):
        f=self.paths[0]
        idx=f.with_name("contents.typ")
        idx.write_text('#include "0.typ"\n#include "0.typ"\n#include "0-backup.typ"\n'
                       '#include "../1.typ"\n#include x\n#include "3.typ"\n#include "4.typ"\n')
        f.with_name("3.typ").symlink_to(self.paths[1])
        f.with_name("4.typ").write_text("$ broken")
        self.paths[2].unlink()
        report=corpus.build(self.root,SYNTAX,self.dest)
        self.assertEqual(report["status"],"partial")
        self.assertEqual(report["failures"],{"unavailable":2,"syntax_error":1})
        self.assertEqual(report["exclusions"],{"not_a_literal_chapter_body":3,"repeated_include":1})
        self.assertEqual([r["order"] for r in load(self.dest/"manifest.json")["files"][:3]],[1,6,7])
        check=verify(self.root,SYNTAX,self.dest)
        self.assertEqual(check["status"],"verified_partial")

    def test_replay_mask_isolation_permissions_and_relocation(self):
        before=[p.read_bytes() for p in self.paths]
        with patch.object(corpus,"VALIDATION",self.dir/"validation"):
            args=["--root",self.root,"--dataset",self.dest]
            first=cli("corpus-build",*args)
            second=cli("corpus-verify",*args,"--replay")
            self.assertEqual(first["fingerprint"],second["fingerprint"])
            self.assertEqual(second["examples"],2)
            cli("corpus-build",*args,code=2)
            cli("corpus-build","--root",self.root,"--dataset",self.root/"forbidden",code=2)
        self.assertEqual(before,[p.read_bytes() for p in self.paths])
        for f in self.dest.rglob("*.json"):
            self.assertFalse(f.stat().st_mode&0o077)
            self.assertNotIn(str(self.root),f.read_text())
        other=self.dir/"moved"
        self.root.rename(other)
        self.assertEqual(first["fingerprint"],corpus.build(other,SYNTAX,self.dir/"next")["fingerprint"])
        old=load(self.dest/"views"/(load(self.dest/"manifest.json")["files"][0]["id"]+".json"))
        self.assertEqual(old["themes"]["dark"]["reason"],"no_pdf")
        self.assertIsNone(old["themes"]["light"]["box_pt"])

    def test_no_tag_derived_edge_or_sibling_view_across_folds(self):
        self.paths[3].write_text("Another topic.\n"+DUAL.replace("hidden-","forbidden-"))
        corpus.build(self.root,SYNTAX,self.dest)
        s=load(self.dest/"splits.json")
        self.assertEqual(s["examples"],{"train":0,"validation":0,"test":2})
        self.assertEqual(s["units"][1]["skip"],"cross_split_duplicate")
        for u in s["units"]:
            self.assertEqual(u["views"],[u["equation"]+":light",u["equation"]+":dark"])
        masked=(self.dest/"masked/test.json").read_text()
        for forbidden in ("red","blue","forbidden","tag","origin","target","sha256","label","annotation"):
            self.assertNotIn(forbidden,masked)
        self.assertEqual(verify(self.root,SYNTAX,self.dest)["split_violations"],0)

    def test_content_and_source_changes_rejected(self):
        corpus.build(self.root,SYNTAX,self.dest)
        f=self.paths[1]
        old=f.read_bytes()
        f.write_text("changed")
        with self.assertRaisesRegex(ValueError,"Source has changed"):
            verify(self.root,SYNTAX,self.dest)
        f.write_bytes(old)
        save(self.dest/"masked/train.json",{"target":0})
        with self.assertRaisesRegex(ValueError,"Artifact changed"):
            verify(self.root,SYNTAX,self.dest)

    def test_partition_uses_the_same_lineage_as_the_manifest(self):
        family=save(self.dir/"family",{"variants":[]})
        a,b=self.paths[0],self.paths[3]
        changed={"original":str(b.relative_to(self.root)),"variant":str(a.relative_to(self.root)),
                 "original_sha256":digest(b.read_bytes()),"variant_sha256":digest(a.read_bytes())}
        corpus.build(self.root,SYNTAX,self.dest,lineage=family)

        def swap(path,*args,**kwargs):
            data=read(path,*args,**kwargs)
            if path==family:
                save(path,{"variants":[changed]})
            return data

        with patch.object(corpus,"read",side_effect=swap):
            corpus.build(self.root,SYNTAX,self.dest.parent/"second",lineage=family)
        for name in ("manifest.json","splits.json"):
            self.assertEqual((self.dest/name).read_bytes(),(self.dest.parent/"second"/name).read_bytes())

    def test_build_and_verify_use_the_bytes_hashed_for_each_manifest(self):
        family=save(self.dir/"family",{"variants":[]})
        renders=save(self.dir/"renders",{"format":"math-corpus-renderings-v1","items":[]})
        original={p:p.read_bytes() for p in (family,renders)}

        def replace_after_read(path,*args,**kwargs):
            raw=read(path,*args,**kwargs)
            if path in original:
                path.write_bytes(b"{}")
            return raw

        with patch.object(corpus,"read",side_effect=replace_after_read):
            corpus.build(self.root,SYNTAX,self.dest,lineage=family,renderings=renders)
        manifest=load(self.dest/"manifest.json")
        for name,path in (("lineage",family),("renderings",renders)):
            self.assertEqual(manifest[name+"_sha256"],digest(original[path]))
            path.write_bytes(original[path])
        with patch("math_runner.study.corpus.verify.read",side_effect=replace_after_read):
            result=verify(self.root,SYNTAX,self.dest,lineage=family,renderings=renders)
            self.assertEqual(result["split_violations"],0)
        with self.assertRaisesRegex(ValueError,"Restore the bound"):
            verify(self.root,SYNTAX,self.dest,lineage=family,renderings=renders)

    def test_hash_bound_variants_and_known_duplicates_never_cross_splits(self):
        a,b=self.paths[0],self.paths[3]
        def item(x,y):
            return {"original":str(x.relative_to(self.root)),"variant":str(y.relative_to(self.root)),
                    "original_sha256":digest(x.read_bytes()),"variant_sha256":digest(y.read_bytes())}
        family=save(self.dir/"family",{"variants":[item(a,b)]})
        self.paths[2].write_bytes(a.read_bytes())
        corpus.build(self.root,SYNTAX,self.dest,lineage=family)
        split=load(self.dest/"splits.json")
        roles=split["files"]
        self.assertTrue(all(r["split"]=="test" for r in roles.values() if r["collection"]!="pde1"))
        self.assertEqual(verify(self.root,SYNTAX,self.dest,lineage=family)["split_violations"],0)
        with self.assertRaises(ValueError):
            splits.assign(load(self.dest/"manifest.json")["files"],[],0,[item(a,b),item(b,a)])
        with self.assertRaises(ValueError):
            splits.assign(load(self.dest/"manifest.json")["files"],[],0,[{**item(a,b),"variant_sha256":"0"*64}])

    def test_same_derivation_in_a_different_file_is_quarantined(self):
        self.paths[3].write_text("Different topic.\n$ x + y = z. $")
        corpus.build(self.root,SYNTAX,self.dest)
        rows=load(self.dest/"splits.json")["units"]
        self.assertEqual(rows[0]["skip"],"cross_split_duplicate")
        self.assertIsNone(rows[0]["split"])
        self.assertEqual(rows[0]["duplicate_group"],rows[-1]["duplicate_group"])
        self.assertEqual(rows[-1]["split"],"test")

    def test_real_bound_pdf_both_themes_and_stale_source_map_or_pdf(self):
        source=self.paths[0]
        source.write_text('''#let dark = sys.inputs.at("theme") == "dark"
#set page(width: 95mm, height: 39mm, margin: 6mm, fill: if dark {black} else {white})
#set text(fill: if dark {white} else {black})
$ a = b $
By symmetry.''')
        raw=source.read_bytes()
        info=measure(raw.decode(),SYNTAX,structure=True)
        g=graph(raw.decode())
        entries=[]
        for theme in render.THEMES:
            pdf=self.dir/(theme+".pdf")
            # Only this test's literal source is compiled. Production uses pre-built artifacts.
            p=subprocess.run(["typst","compile","--creation-timestamp","0","--input","theme="+theme,
                              str(source),str(pdf)],capture_output=True,check=True,timeout=20)
            self.assertFalse(p.stderr)
            doc=pdf_document(pdf.read_bytes())
            obj={"id":"x","term":{"source":[raw.index(b"a ="),raw.index(b"a =")+1],"page":1,"words":[1]},
                 "note":"By symmetry.","mode":"prose","role":"justification"}
            bound=visual_search.bind(raw,info,doc,[obj],[])
            link=save(self.dir/(theme+".json"),bound)
            entry={"source":str(source.relative_to(self.root)),"theme":theme,"source_sha256":g.t.sha,
                   "pdf":pdf.name,"map":link.name,"pdf_sha256":digest(pdf.read_bytes()),
                   "map_sha256":digest(link.read_bytes())}
            entries.append(entry)
        specs=save(self.dir/"views",{"format":"math-corpus-renderings-v1","items":entries})
        corpus.build(self.root,SYNTAX,self.dest,renderings=specs)
        self.assertEqual(verify(self.root,SYNTAX,self.dest,renderings=specs)["status"],"verified")
        fid=load(self.dest/"manifest.json")["files"][0]["id"]
        rendered=load(self.dest/f"views/{fid}.json")
        self.assertFalse(rendered["same_pdf_both_themes"])
        for k in render.THEMES:
            region=rendered["themes"][k]["regions"][0]
            self.assertEqual((region["origin"],region["theme"],region["page"]),("rendered",k,1))
            self.assertEqual(len(region["box_pt"]),4)
        for key in ("source","pdf","map"):
            wrong=render._view(g,SYNTAX,self.dir,"light",{**entries[0],key+"_sha256":"1"*64})
            self.assertEqual(wrong["reason"],"stale_"+key)
            self.assertIsNone(wrong["box_pt"])
        wrong=render._view(g,SYNTAX,self.dir,"light",
                           {**entries[0],"map":entries[1]["map"],"map_sha256":entries[1]["map_sha256"]})
        self.assertEqual(wrong["reason"],"stale_binding")
        (self.dir/"dark.pdf").write_bytes(b"%PDF-changed")
        with self.assertRaisesRegex(ValueError,"Rendered evidence changed"):
            verify(self.root,SYNTAX,self.dest,renderings=specs)
