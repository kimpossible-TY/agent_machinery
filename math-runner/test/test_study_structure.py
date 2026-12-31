"""Structural evidence and observed ordering. No survey or private fixtures."""
from __future__ import annotations

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from math_runner import aci, gate, reader_policy, state_machine as run
from math_runner.cli import main
from math_runner.config import MathRunnerConfig
from math_runner.study.files import digest
from math_runner.study.measure import measure
from math_runner.study import structure_model as sm

CONFIG = MathRunnerConfig.from_env()
SYNTAX = Path(CONFIG.typst_lint_bin).resolve().parent


def rubric(text,steps):
    return {"source_sha256":digest(text.encode()),"lines":[1,len(text.splitlines())],"rubric":"trial",
            "context":{"problem_latency":0.,"physical_intuition":0.},
            "steps":[{"id":name,"formula":f,"verbal":v} for name,f,v in steps]}


def declarations(text,nodes,links):
    return {"source_sha256":digest(text.encode()),"lines":[1,len(text.splitlines())],
            "items":[{"id":uid,"kind":k,"formula":f,"verbal":v} for uid,k,f,v in nodes],
            "links":list(links)}


def graph(text,steps=None,items=(),links=()):
    spec = rubric(text,steps) if steps else None
    return measure(text,SYNTAX,steps=spec,relations=declarations(text,items,links))["structure"]


class StructureTests(unittest.TestCase):
    def test_cues_are_not_claims(self):
        text = "한글 단락. The shift $b$ is fixed. Smoothness lets us interchange derivatives."
        g = graph(text)
        ref, = g["references"]
        self.assertEqual((ref["binding"],ref["placement"]),("unknown","adjacent"))
        self.assertEqual(g["prerequisites"],[])
        self.assertIsNone(g["signals"]["reconstruction"])
        self.assertIsNone(g["signals"]["formula_lag"])
        self.assertNotIn("Smoothness",json.dumps(g))
        self.assertEqual(g["nodes"][ref["object"]]["basis"],"candidate")
        for i in (ref["object"],ref["mention"]):
            e = g["nodes"][i]["evidence"]
            self.assertEqual(digest(text.encode()[e["start"]:e["end"]]),e["sha256"])
        self.assertEqual(g["coverage"]["reviewed_bindings"],0)
        self.assertEqual(g["graph_sha256"],digest({k:v for k,v in g.items() if k!="graph_sha256"}))

    def test_cues_do_not_escape_syntax_or_scope(self):
        x = '`the shift` // the shift\n#let x = "the shift"\n$ "the shift" $\n\n한글로 the shift를 쓴다.'
        self.assertEqual(measure(x,SYNTAX,"1:3",structure=True)["structure"]["references"],[])
        x = x.replace("shift를","shift 를")
        finding, = measure(x,SYNTAX,"5:5",structure=True)["structure"]["findings"]
        self.assertEqual(x.encode()[slice(*finding["bytes"])],b"the shift")
        self.assertEqual(finding["line"],5)
        self.assertFalse(graph("The shift operator acts on functions.")["findings"])
        self.assertFalse(graph("The horizontal derivative of the first component $partial_x v_1$ vanishes.")["findings"])
        self.assertEqual(len(graph("The vertical derivative of the second component vanishes.")["references"]),1)
        self.assertFalse(graph("수평 미분 $partial_x v_1$과 이동량 $a$를 쓴다.")["findings"])

    def test_explicit_links_and_order(self):
        items = [("m","mention",None,"the shift"),("a","object","$a$",None)]
        edges = [["m","refers_to","a"]]
        near,far = ("Let the shift $a$ be real. To reverse it, put $y=x-a$.",
                    "Let $a$ be real. To cancel out the shift, put $y=x-a$.")
        left,right = [graph(text,[("s","y=x-a",None)],items,edges) for text in (near,far)]
        self.assertEqual(left["references"][0]["placement"],"local")
        self.assertEqual(right["references"][0]["placement"],"distant")
        self.assertEqual(right["references"][0]["binding"],"declared")
        self.assertEqual(right["signals"]["unpaired_mention"],1)
        self.assertEqual(left["signals"]["unpaired_mention"],0)
        self.assertEqual(left["steps"],right["steps"])

    def test_declared_complement_is_distinct_from_restatement(self):
        words = "Apply the product rule"
        eq = "$ (f g)'=f' g+f g'. $"
        steps = [("expand","f' g+f g'",words)]
        items = [("reason","justification",None,words)]
        sentence = words+" to identify the derivative."
        for kind,lag in (("complements",0),("restates",1)):
            rel = [["reason",kind,"expand"]]
            g = graph(sentence+"\n"+eq,steps,items,rel)
            self.assertEqual(g["steps"][0]["content_relation"],kind)
            self.assertEqual(g["signals"]["formula_lag"],lag)
            self.assertEqual(g["signals"]["restatement"],lag)
            self.assertEqual(g["coverage"]["roles"],{"justification":1})
            reverse = graph(eq+"\n"+sentence,steps,items,rel)
            self.assertEqual(reverse["signals"]["formula_lag"],0.)
            self.assertEqual(reverse["signals"]["restatement"],lag)
        observed = graph(sentence+"\n"+eq,steps)
        self.assertEqual(observed["steps"][0]["content_relation"],"unknown")
        self.assertEqual(observed["steps"][0]["verbal_vs_formula"],"before")

    def test_multi_sentence_role_is_attached_to_both_sentences(self):
        words = "A spring oscillates. Its energy stays constant."
        g = graph(words+"\n\nWhy?",items=[("intro","motivation",None,words)])
        self.assertEqual(sum(e["kind"]=="overlaps" for e in g["edges"]),2)
        self.assertTrue(all(type(e["to"]) is int for e in g["edges"]))

    def test_unknown_missing_late_and_cyclic_dependencies(self):
        text = "Thus $u=0$. Assume $a>0$."
        items = [("goal","conclusion","u=0",None),("sign","assumption","a>0",None)]
        edges = [["goal","requires","sign"]]
        late = graph(text,None,items,edges)
        self.assertEqual(late["prerequisites"][0]["status"],"later")
        self.assertEqual(late["signals"]["reconstruction"],0.)
        missing = [items[0],("sign","assumption",None,None)]
        self.assertIsNone(graph(text,None,missing)["signals"]["reconstruction"])
        g = graph(text,None,missing,edges)
        self.assertEqual(g["signals"]["reconstruction"],1.)
        self.assertEqual(g["prerequisites"][0]["status"],"unexpressed")
        self.assertIsNone(g["nodes"][g["prerequisites"][0]["required"]]["evidence"])
        for links in ([["goal","requires","s"],["s","requires","goal"]],
                      [["goal","requires","unknown"]],edges*2,[["goal","refers_to","sign"]]):
            with self.assertRaises(ValueError):
                graph(text,[("s",None,None)],items,links)

    def test_bad_declarations_and_ambiguous_anchors(self):
        text = "For $a$ let the shift be $a$."
        rel = declarations(text,[("a","object","$a$",None)],[])
        for spec in (rel, {**rel,"source_sha256":"0"*64},{**rel,"lines":[True,1]},
                     {**rel,"items":[{"id":"x"}]}, {**rel,"items":[],"links":[["a","requires","a"]]}):
            with self.assertRaises(ValueError):
                measure(text,SYNTAX,relations=spec)
        with self.assertRaises(ValueError):
            graph(text,None,[("m","mention",None,"the shift"),("v","mention",None,"shift")])
        with self.assertRaises(ValueError):
            graph("Let $v=0$.",[("s",None,None)],[("a","purpose",None,"Let")],[["a","complements","s"]])

    def test_advice_for_a_delayed_display_without_a_rubric(self):
        text = ("Differentiating the sum gives velocity times acceleration plus frequency squared times "
                "position times velocity. The remaining terms cancel.\n$ E'=0. $")
        g = graph(text)
        self.assertEqual({h["rule"] for h in g["findings"]},{"show_calculation","place_calculation"})
        self.assertTrue(any(e["kind"]=="precedes_display" and e["content_relation"]=="unknown"
                            for e in g["edges"]))
        self.assertIsNone(g["signals"]["verbal_only"])
        self.assertFalse(graph("By the chain rule,\n$ E'=0. $")["findings"])

    def test_formulation_checks_are_offline_and_reproducible(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            text = "Set $y=x-a$."
            paths = [root/name for name in ("example.typ","steps.json","relations.json","result.json")]
            paths[0].write_text(text)
            paths[1].write_text(json.dumps(rubric(text,[("s","y=x-a",None)])))
            paths[2].write_text(json.dumps(declarations(text,[],[])))
            output = StringIO()
            with redirect_stdout(output):
                code = main(["study","measure",str(paths[0]),"--steps",str(paths[1]),
                             "--relations",str(paths[2]),"--output",str(paths[3])])
            self.assertEqual(code,0)
            result = json.loads(paths[3].read_text())
            self.assertEqual(result["call_count"],0)
            self.assertEqual(result["structure"],graph(text,[("s","y=x-a",None)]))
            self.assertNotIn("structure",json.loads(output.getvalue()))
            self.assertEqual(paths[3].stat().st_mode & 0o777,0o600)
            self.assertEqual(sm.point(result)["peak_burden"],0)
            corrupt = deepcopy(result)
            corrupt["structure"]["signals"]["formula_lag"] = 1
            with self.assertRaises(ValueError):
                sm.point(corrupt)

class ReaderPolicyTests(unittest.TestCase):
    def test_scoping_reader_roles_does_not_load_study(self):
        script = """
import sys
from math_runner import reader_policy
sys.modules["math_runner.study"] = None
rows = [{"evidence": {"line": 3, "end_line": 3}, "basis": "suggested",
         "roles": ["purpose"]}]
result = reader_policy.scoped({"role_rows": rows, "findings": []}, [(3, 4)])
assert result["role_summary"]["examples"][0]["roles"] == ["purpose"]
"""
        result = subprocess.run([sys.executable, "-B", "-c", script],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.config = MathRunnerConfig.from_env(state_dir=self.folder/"state")
        self.path = self.folder/"draft.typ"
        self.text = ("#let paragraph_tab = h(1em)\n=== A\n\n#paragraph_tab\n"
                     "Subtract the shift from the integration variable.\n"
                     "\n=== B\n\n#paragraph_tab\n"
                     "The horizontal derivative of the first component vanishes.\n")
        self.path.write_text(self.text)

    def test_author_and_both_aci_modes_share_preferences_and_respect_scope(self):
        scope = {"mode":"lines","subsection_ids":["S01"],"lines":[5,5]}
        author = run._build_authoring_prompt(self.config,target_file=str(self.path),
                                             scope=scope,user_prompt="Revise this derivation.")
        self.assertIn(reader_policy.prompt(),author)
        target = {"line_start":5,"line_end":5,"subsection_id":"S01"}
        prompts = [run._build_scoped_fix_prompt(self.config,target_file=self.path,repair_targets=[target])]
        for mode in ("expand_structure","patch_local"):
            prompts.append(aci.build_aci_repair_prompt(
                mode=mode,target_file=self.path,text=self.text,scope_info=scope,allowed_spans=[(5,5)],
                repair_targets=[target],config=self.config))
        for p in prompts:
            self.assertIn(reader_policy.prompt(),p)
            self.assertEqual(p.count("L0005 [name_object]"),1)
            self.assertNotIn("L0010 [name_object]",p)
            self.assertNotIn("H02",p)
            self.assertNotIn("probability",p)
        self.assertEqual(self.text,self.path.read_text())

    def test_advisory_findings_cannot_block_or_open_a_repair(self):
        options = dict(subsection_id="S01",dry_run=True,check_compile=True,repo_root_arg=self.folder)
        report = gate.run_gate(self.config,self.path,**options)
        self.assertTrue(report["passed"] and report["compile_check"]["passed"])
        self.assertFalse(report["repair_targets"] or report["gemini_api_called"])
        self.assertIn("L5 [name_object]",gate.format_gate_human(report))
        self.assertNotIn("L10 [name_object]",gate.format_gate_human(report))
        notes = report.pop("reader_style")
        self.assertEqual(notes["counts"],{"name_object":1,"show_calculation":1})
        self.assertTrue(notes["advisory_only"])
        with patch("math_runner.study.measure.measure",side_effect=RuntimeError("hidden test details")):
            other = gate.run_gate(self.config,self.path,**options)
        unavailable = other.pop("reader_style")
        self.assertEqual(unavailable["status"],"unavailable")
        self.assertNotIn("hidden test details",str(unavailable))
        for k in ("passed","warning_count","warnings","defect_count","repair_targets","failed_stage"):
            self.assertEqual(other[k],report[k])

    def test_multiple_sections_have_independent_openings(self):
        text = ("=== A\n\nState a question.\n\n=== B\n\nImagine a spring.\n\n"
                "Which quantity stays constant?\n")
        notes = reader_policy.inspect_text(text,self.config)
        self.assertEqual(reader_policy.scoped(notes,[(1,3)])["counts"],{})
        self.assertEqual(reader_policy.scoped(notes,[(5,9)])["counts"],{"useful_motivation":1})

    def test_failing_manuscript_still_fails(self):
        self.path.write_text("=== Test\n\n#proof[Given: $a=b$.]\n")
        report = gate.run_gate(self.config,self.path,subsection_id="S01",dry_run=True,repo_root_arg=self.folder)
        self.assertFalse(report["passed"])
        self.assertEqual(report["failed_stage"],"typst-lint")
        self.assertTrue(report["repair_targets"])
        self.assertFalse(report["gemini_api_called"])
