"""No personal data, network dependencies or archived stimuli needed."""
from __future__ import annotations

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from http.client import HTTPConnection
from io import StringIO
import json
import os
import shutil
import subprocess
from pathlib import Path
from socket import create_connection
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
import unittest
from unittest.mock import patch

from math_runner import _publish
from math_runner.cli import main
from math_runner.study import behavior, corpus, paths
from math_runner.study.behavior import analysis, bank, collector, design, observations, relations
from math_runner.study.files import decode, digest, read

row = relations.row


def statements():
    return {"format":relations.FORMAT, "id":"kernel", "task":"Read a kernel as a preimage.",
            "facts":{"definition":["equality","ker T","{v | T(v) = 0}"],
                     "inverse":["representation","ker T","T⁻¹({0})"],
                     "irrelevant":["implies","T is injective","ker T = 0"]},
            "given":["definition"], "goals":["inverse"],
            "a":[row("ker T = {v | T(v) = 0}", "definition")],
            "b":[row("기억할 식　ker T = T⁻¹({0})", ("inverse","ker T = T⁻¹({0})"))]}


class ExplicitRelations(unittest.TestCase):
    def test_evidence_points_at_original_utf8_bytes(self):
        d = statements()
        r = relations.compare(d)
        proof = r["b"]["reviewed_occurrences"][0]
        raw = d["b"][0]["text"].encode()
        span = raw[proof["start_byte"]:proof["end_byte"]]
        self.assertEqual(span.decode(), "ker T = T⁻¹({0})")
        self.assertEqual(digest(span), proof["witness_sha256"])
        self.assertEqual(r["a"]["given_repeated"], ["definition"])
        self.assertEqual(r["change"]["new_goal_links_in_math"], ["inverse"])
        self.assertEqual(r["change"]["net_goal_coverage"], 1)
        for flag in ("truth_verified", "logical_independence_verified", "preference_inferred",
                     "behavior_observed"):
            self.assertFalse(r[flag])

    def test_added_formula_without_new_task_content(self):
        d = statements()
        d["a"] += [row("T의 핵은 영점의 원상이다.", "inverse", mode="prose")]
        d["b"] += [*d["a"], *d["b"]]
        r = relations.compare(d)
        self.assertEqual(r["b"]["repeated_in_text"], 2)
        self.assertGreater(r["change"]["math_chars_delta"], 0)
        self.assertEqual(r["change"]["from_prose_to_formula"], ["inverse"])
        self.assertEqual(r["change"]["new_goal_links_in_math"], [])
        self.assertEqual(r["change"]["net_goal_coverage"], 0)

    def test_equal_formula_share_different_goal_and_signed_reversal(self):
        d = statements()
        d["b"].append(row("T injective ⇒ ker T = 0", "irrelevant"))
        diff = relations.compare(d)["change"]
        self.assertEqual(diff["share_delta"], 0)
        self.assertEqual(diff["new_goal_links"], ["inverse"])
        self.assertEqual(diff["added_confirmed"], ["inverse", "irrelevant"])
        d["b"], d["a"] = d["a"], d["b"]
        reverse = relations.compare(d)["change"]
        self.assertEqual(reverse["lost_goal_links"], diff["new_goal_links"])
        self.assertEqual(reverse["net_goal_bounds"], [-1., -1.])
        self.assertEqual(reverse["math_chars_delta"], -diff["math_chars_delta"])

    def test_swapped_relations_can_have_zero_net_change(self):
        d = statements()
        d.update(given=[], goals=["definition","inverse"])
        r = relations.compare(d)["change"]
        self.assertEqual(r["net_goal_coverage"], 0)
        self.assertEqual((r["new_goal_links"],r["lost_goal_links"]), (["inverse"],["definition"]))

    def test_unknown_is_not_absence(self):
        d = statements()
        d["a"].append(row("not annotated", unreviewed=True))
        r = relations.compare(d)
        self.assertFalse(r["complete_review"])
        self.assertIsNone(r["change"]["new_goal_links"])
        self.assertIsNone(r["change"]["net_goal_coverage"])
        self.assertEqual(r["change"]["net_goal_bounds"], [0., 1.])
        d["b"] = [row("unseen", unreviewed=True)]
        self.assertEqual(relations.compare(d)["change"]["net_goal_bounds"], [-1., 1.])

    def test_canonicalize_reviewed_symmetry_and_unicode(self):
        d = statements()
        d["facts"]["alias"] = ["equality","{v | T(v) = 0}","ker T"]
        with self.assertRaises(ValueError):
            relations.compare(d)
        d["facts"]["alias"] = ["equivalence","é","u"]
        d["facts"]["combined"] = ["equivalence","u","e\u0301"]
        with self.assertRaises(ValueError):
            relations.compare(d)
        d["facts"]["combined"][0] = "implies"
        relations.compare(d)

    def test_reject_stale_ambiguous_or_inconsistent_review(self):
        d = statements()
        bad = {**d["a"][0],"claims":[{"id":"inverse","quote":d["a"][0]["text"]}]}
        for item in (bad, {**bad,"text":"tamper"}, row("xx",("inverse","x")),
                     row("x",("inverse","y")), row("x","unknown"), row("x","inverse","inverse"),
                     row("x\ny"), row("x",mode="picture")):
            with self.subTest(example=item), self.assertRaises(ValueError):
                relations.compare({**d,"b":[item]})
        for goals in ([], ["inverse"]*2, ["definition"], ["other"]):
            with self.assertRaises(ValueError):
                relations.compare({**d,"goals":goals})

    def test_tasks_control_scope_even_for_identical_text(self):
        d = statements()
        d["goals"] = ["irrelevant"]
        r = relations.compare(d)["change"]
        self.assertEqual(r["added_confirmed"], ["inverse"])
        self.assertEqual(r["new_goal_links"], [])
        self.assertEqual(r["net_goal_bounds"], [0.,0.])


class Assignment(unittest.TestCase):
    def test_blind_projection_is_exact_and_local(self):
        plan, page = behavior.materialize(design.SEED,0)
        self.assertEqual(behavior.materialize(design.SEED,0), (plan,page))
        clean = json.loads(page.decode().split("const plan=",1)[1].split(";\n",1)[0])
        self.assertEqual(set(clean), {"trials","fingerprint","response","max_events"})
        expected = [{k:t[k] for k in ("id","phase","view")} for t in plan["trials"]]
        self.assertEqual(clean["trials"], expected)
        self.assertNotIn(b"<script src=",page)
        self.assertNotIn(b"navigator.sendBeacon",page)
        plan["trials"][0]["view"]["ask"] = "</script><div id=leak>"
        self.assertNotIn(b"</script><div id=leak>",behavior.reader_page(plan))

    def test_previous_protocol_plan_restores_from_issued_pin(self):
        plan, page = behavior.materialize(design.SEED, 0, previous=True)
        self.assertEqual(plan["protocol"]["runner"], "0.15.0")
        self.assertEqual(plan["protocol"]["code"], behavior.TASK_015)
        self.assertEqual(behavior._code(("__init__.py", "collector.py")), behavior.CORE_015)
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "experiment" / "state" / "issued"
            folder.mkdir(parents=True)
            (folder / "plan.json").write_text(json.dumps(plan, ensure_ascii=True, allow_nan=False))
            (folder / "reader.html").write_bytes(behavior.reader_page(plan, legacy=True))
            with patch.object(corpus, "VALIDATION", root):
                restored, html = behavior.restore(folder, plan["fingerprint"])
            self.assertEqual(restored, plan)
            self.assertEqual(html, page)

    @unittest.skipUnless(shutil.which("node"), "Node required to exercise both reader click handlers")
    def test_receipt_timeout_restores_controls_with_same_request_policy(self):
        script = """
const assert = require('node:assert/strict');
const body = require('node:fs').readFileSync(0, 'utf8');
const elements = new Map();
const controls = [{disabled: false}, {disabled: false}];
const $ = (id) => {
  if (!elements.has(id)) elements.set(id, {disabled: false});
  return elements.get(id);
};
$('end').querySelectorAll = () => controls;
const location = {pathname: '/' + 'a'.repeat(32)};
const local = true, receipt = '{"rows":[]}', record = {rows: []};
let busy = false, mode = 'end', expire, cleared, sent, fellBack;
const fallback = () => { fellBack = true; };
const setTimeout = (callback, ms) => {
  assert.equal(ms, 10000);
  expire = callback;
  return 1;
};
const clearTimeout = (timer) => { assert.equal(timer, 1); cleared = true; };
const fetch = (path, request) => {
  assert.equal(path, location.pathname);
  assert.equal(request.method, 'POST');
  assert.equal(request.body, receipt);
  assert.equal(request.credentials, 'omit');
  assert.equal(request.cache, 'no-store');
  assert.equal(request.redirect, 'error');
  assert.equal(request.referrerPolicy, 'no-referrer');
  assert.equal(request.headers['Content-Type'], 'application/json');
  sent = true;
  return new Promise((resolve, reject) => {
    request.signal.addEventListener('abort', () => reject(Error('timed out')));
    expire();
  });
};
eval(body);
$('save').onclick().then(() => {
  assert(sent);
  assert(cleared);
  if (process.argv[1] === 'behavior') {
    assert($('export').open);
    assert(!$('effort').disabled);
    assert(!$('save').disabled);
  } else {
    assert(fellBack);
    assert(controls.every(button => !button.disabled));
  }
}).catch(error => { console.error(error); process.exitCode = 1; });
"""
        for name, built in (("behavior", behavior.materialize(1, 2)),
                            ("paths", paths.materialize())):
            with self.subTest(reader=name):
                page = built[1].decode()
                click = page.rsplit("$('save').onclick=async()=>{", 1)[1]
                tail = "\n  };" if name == "behavior" else "\n};"
                code = "$('save').onclick=async()=>{" + click.split(tail, 1)[0] + "\n};"
                result = subprocess.run(["node", "-e", script, name], input=code,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_different_seeds_and_bounds(self):
        a,b = design.make(1),design.make(2)
        self.assertNotEqual(a["trials"],b["trials"])
        self.assertEqual(a["bank_sha256"], b["bank_sha256"])
        for args in ((-1,0), (2**32,0), (0,12), (0,-1), (True,1), (0,False), (1.,0)):
            with self.assertRaises(ValueError):
                design.make(*args)

    def test_cues_are_the_only_visual_manipulation(self):
        forms = [design.make(form=i) for i in range(12)]
        for versions in zip(*(p["trials"] for p in forms),strict=True):
            q = versions[0]
            self.assertEqual(len({(t["id"],t["topic"]) for t in versions}), 1)
            if q["phase"]=="search":
                self.assertEqual(Counter(t["arm"] for t in versions),dict.fromkeys(design.CUES,3))
                base = [{k:v for k,v in t["view"].items() if k!="marked"} for t in versions]
                self.assertTrue(all(u==base[0] for u in base))
                for t in versions:
                    self.assertEqual(t["key"],q["key"])
                    stats = t["evidence"]["cue"]
                    self.assertEqual((stats["missed"],stats["extra"],stats["local_reduction_bits"]),
                                     {"all":(0,6,0.),"precise":(0,0,2.),"none":(2,0,0.),
                                      "partial":(1,0,0.)}[t["arm"]])
            elif q["phase"]=="reason":
                self.assertEqual(Counter(t["arm"] for t in versions), dict.fromkeys(design.FORMS,4))
                self.assertEqual(len({digest([t["view"]["opts"],t["key"]]) for t in versions}),1)
            elif q["phase"]=="preference":
                self.assertEqual(Counter(t["evidence"]["link_side"] for t in versions), {"A":6,"B":6})
                self.assertEqual(q["view"]["arms"][::-1], versions[1]["view"]["arms"])

    def test_balanced_blocks_locations_and_options(self):
        for seed in (0,1,25,65,design.SEED,2**32-1):
            p = design.make(seed)
            items = p["trials"]
            self.assertEqual(len({t["topic"] for t in items}), 21)
            self.assertEqual(p["matrix_all_forms"]["rank"], 3)
            for b in ("product","move","transfer","reason"):
                block = [t for t in items if t["block"]==b]
                positions = sorted(i for t in block for i in t["key"])
                n = 8 if block[0]["phase"]=="search" else 3
                self.assertEqual(positions,list(range(n)))
                self.assertEqual(len({t["arm"] for t in block}),len(block))
            for b in ("short","repeat"):
                self.assertEqual(sorted(t["evidence"]["link_side"] for t in items if t["block"]==b),
                                 ["A","B"])

    def test_meta_comparison_uses_declared_goal_once(self):
        for case in bank.catalogue():
            changes = [relations.compare(bank.contrast(case,"short",k))["change"] for k in design.FORMS]
            self.assertEqual([c["net_goal_coverage"] for c in changes], [0.,0.,1.])
            self.assertEqual([c["share_delta"] for c in changes], [0.,0.,0.])
            self.assertGreater(changes[1]["math_chars_delta"],0)
            self.assertEqual(changes[2]["new_goal_links_in_math"], ["link"])


def synthetic(plan, votes=None):
    """Marked rehearsal, never a historical or reader response."""
    choices = iter(votes) if votes else None
    items = []
    for t in plan["trials"]:
        if t["phase"]=="preference":
            key = [next(choices) if choices else "AB".index(t["evidence"]["link_side"])]
        else:
            key = t["key"]
        duration = 600 if t["arm"]=="precise" else 1200
        events = [[duration-200*(len(key)-1-i),"mouse",a] for i,a in enumerate(key)]
        items.append({"id":t["id"],"events":events,"status":"answer","ms":duration,"flags":[],
                      "environment":[960,780,200,100],"previous":0,"frame_ms":20})
    return {"format":observations.FORMAT,"origin":"rehearsal","plan_sha256":plan["fingerprint"],
            "seen":"first","theme":"dark","device":"computer","zoom":"100","effort":3,
            "end":"complete","rows":items}


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan, cls.page = behavior.materialize(design.SEED,0)

    def setUp(self):
        self.session = synthetic(self.plan)

    def score(self,record=None):
        return analysis.score(self.plan,self.session if record is None else record)

    def test_block_contrasts_and_effort(self):
        result = self.score()
        self.assertEqual(result, self.score())
        self.assertEqual(result["origin"],"rehearsal")
        self.assertFalse(result["reader_reported"])
        self.assertEqual(result["calibration"]["timed_correct"],3)
        self.assertEqual(result["effort_out_of_five"],3)
        self.assertEqual(result["burden"]["selection_count"],32)
        self.assertEqual(result["burden"]["exposure_ms"],24000)
        self.assertEqual(result["search"]["precise"]["baseline_difference_ms"]["median"],-600)
        self.assertEqual(result["search"]["precise"]["correct_first_ms"]["median"],400)
        self.assertEqual(result["search"]["precise"]["correct_ms"]["median"],600)
        for i,c in enumerate(result["contrasts"]):
            self.assertEqual(c["accuracy"]["reference"]["assignments"],576 if i<3 else 36)
            self.assertEqual(c["accuracy"]["reference"]["two_sided"],1)
            self.assertIsNone(c["log_correct_ms"]["reference"])
            self.assertAlmostEqual(c["log_response_ms"]["time_ratio"],.5 if i<3 else 1)
        back = analysis._contrast([r for r in result["trace"] if r["phase"]=="search"],
                                  "search","none","precise")
        self.assertAlmostEqual(back["log_response_ms"]["time_ratio"],2.)
        self.assertEqual(result["training_updates"],0)
        self.assertFalse(result["gate_changed"])

    def test_strict_directions_and_baselines(self):
        summary = self.score()["preference"]
        self.assertEqual(summary["without_related"]["answered"],3)
        all_ = summary["all"]
        self.assertEqual(all_["chosen_relation"],4)
        self.assertEqual(all_["conditional_on_strict"]["probability_above_half"],31/32)
        checks = all_["direction_checks"]
        self.assertEqual((checks["goal"]["matches"],checks["longer"]["matches"],
                          checks["shorter"]["matches"],checks["longer"]["no_direction"]), (4,2,1,1))
        self.assertEqual(checks["goal_when_equal"]["compared"],1)
        negative = synthetic(self.plan, [1-r["events"][0][2] for r in self.session["rows"][-4:]])
        self.assertEqual(self.score(negative)["preference"]["all"]["conditional_on_strict"]
                         ["probability_above_half"],1/32)

    def test_distinct_weak_tie_rejection_and_defer(self):
        p = self.score(synthetic(self.plan,[2,3,4,5]))["preference"]["all"]
        self.assertEqual(p["ordinary"],{"tie":1,"reject_both":1,"unclear":1})
        self.assertEqual(p["qualified"],{"A":1})
        self.assertIsNone(p["conditional_on_strict"])
        self.assertEqual(p["direction_checks"]["goal"]["compared"],0)
        weak = self.score(synthetic(self.plan,[6]*4))["preference"]["all"]
        self.assertEqual(weak["qualified_relation"],2)
        self.assertEqual(weak["qualified"],{"B":4})

    def test_incomplete_exposures_are_neither_rejected_nor_incorrect(self):
        raw = self.session
        raw["rows"] = raw["rows"][:5]
        raw["rows"][3].update(status="skip", events=[])
        raw["rows"][4].update(status="stop", events=[[392,"mouse",4]])
        raw["end"] = "closed"
        result = self.score()
        self.assertEqual(result["unseen"], [q["id"] for q in self.plan["trials"][5:]])
        self.assertEqual(result["preference"]["all"]["exposed"], 0)
        self.assertEqual(result["trace"][-1]["selected"], [4])
        self.assertNotIn("correct",result["trace"][-1])
        self.assertTrue(all(g["answered"]==g["errors"]==0 for g in result["search"].values()))
        self.assertIsNone(result["contrasts"][0]["accuracy"]["difference"])
        self.assertEqual(result["status"],{"answer":3,"skip":1,"stop":1})
        raw["rows"] = raw["rows"][:3]
        self.assertEqual(len(self.score()["unseen"]),18)  # stopped on break

    def test_reselect_wrong_targets_and_first_time(self):
        q = self.plan["trials"][3]
        x, y = q["key"]
        z = next(i for i in range(8) if i not in q["key"])
        raw = self.session["rows"][3]
        raw.update(events=[[230,"mouse",x],[360,"mouse",x],[460,"mouse",x],[680,"mouse",z]],ms=680)
        r = self.score()
        item = r["trace"][3]
        self.assertTrue(item["first_on_target"])
        self.assertEqual((item["first_ms"],item["repeated_selections"]),(230,2))
        self.assertEqual((item["omitted"],item["extra"]), ([y],[z]))
        group = r["search"][q["arm"]]
        self.assertEqual((group["correct"],group["errors"],group["timed_correct"]),(1,1,1))
        self.assertEqual(group["response_ms"]["observed"],2)
        c = next(c for c in r["contrasts"] if c["second"]==q["arm"])
        self.assertIsNotNone(c["log_response_ms"]["reference"])
        self.assertEqual(len(c["log_correct_ms"]["blocks"]),1)
        self.assertEqual(c["accuracy"]["difference"],.5)

    def test_defer_is_not_wrong_or_included_in_timing(self):
        r = self.session["rows"][11]
        r.update(events=[[920,"touch",3]],ms=920)
        result = self.score()
        item = result["trace"][11]
        self.assertIsNone(item["correct"])
        self.assertTrue(item["deferred"])
        self.assertEqual(item["time_exclusions"],["deferred"])
        group = result["reason"][item["arm"]]
        self.assertEqual((group["answered"],group["deferred"],group["errors"]),(1,1,0))
        self.assertTrue(all(c["accuracy"]["reference"] is None for c in result["contrasts"][3:]))

    def test_question_order_end_and_unknown_fields_rejected(self):
        raw = self.session
        mods = [{"end":"closed"},{"origin":"mock"},{"effort":True},{"effort":0},
                {"plan_sha256":"wrong"},{"rows":[]},{"rows":raw["rows"][1:]},
                {"rows":raw["rows"][:-1]},{"rows":raw["rows"]*2},{"name":"private"},
                {"seen":"yes"},{"zoom":"200"},{"device":"iPhone"},{"theme":"red"}]
        for change in mods:
            with self.subTest(fields=tuple(change)), self.assertRaises(ValueError):
                self.score({**raw,**change})
        raw["rows"][4].update(status="stop",events=[])
        with self.assertRaises(ValueError):
            self.score()

    def test_impossible_event_sequences_rejected(self):
        raw = self.session
        for mod in ({"ms":True},{"frame_ms":1201},{"events":[[0,"mouse",3]]},
                    {"events":[[80,"mouse",2],[1200,"mouse",2]]},
                    {"events":[[700,"mouse",1],[600,"mouse",1],[1200,"mouse",3]]},
                    {"events":[[300,"mouse",0],[1200,"mouse",1],[1200,"mouse",2]]},
                    {"events":[[0,"keyboard",True],[1200,"mouse",5]]},
                    {"events":[[0,"mouse",0],[1200,"mouse",8]]},
                    {"events":[[0,"mouse",0],[1199,"mouse",2]]},
                    {"events":[[0,"other",1],[1200,"mouse",3]]},
                    {"events":[[0,"mouse",0]]*65},{"status":"skip"},
                    {"flags":["resize"]*2},{"flags":["extra"]},{"environment":[5,3,-1,None]},
                    {"previous":False},{"id":"a"},{"notes":"not accepted"}):
            with self.subTest(modification=mod), self.assertRaises(ValueError):
                self.score({**raw,"rows":[{**raw["rows"][0],**mod},*raw["rows"][1:]]})

    def test_suspicious_times_excluded_but_keep_answers(self):
        for config,why in (({"previous":1},"previous_or_uncertain_exposure"),
                           ({"frame_ms":251},"large_frame_gap"),({"flags":["resize"]},"resize"),
                           ({"flags":["background"]},"background"),
                           ({"flags":["no_storage"]},"no_storage")):
            data = synthetic(self.plan)
            data["rows"][3].update(**config)
            row = self.score(data)["trace"][3]
            self.assertEqual(row["time_exclusions"],[why])
            self.assertTrue(row["correct"])
        self.session["seen"] = "unknown"
        result = self.score()
        self.assertEqual(len(result["trace"]),21)
        self.assertFalse(any(t["time_eligible"] for t in result["trace"]))
        self.assertEqual(result["preference"]["all"]["strict"],4)
        self.assertEqual(result["search"]["precise"]["accuracy"],1.)
        self.assertIsNone(result["contrasts"][0]["log_correct_ms"]["time_ratio"])

    def test_duration_boundaries_and_mixed_input(self):
        for duration in (149,150,120000,120001):
            rec = self.session["rows"][0]
            rec["events"][0][0] = 60
            rec["events"][-1][0] = rec["ms"] = duration
            r = self.score()["trace"][0]
            self.assertEqual(r["time_eligible"],duration in (150,120000))
        rec["events"][0][1] = "touch"
        self.assertIn("ambiguous_input",self.score()["trace"][0]["time_exclusions"])

    def test_matching_environment_and_retained_accuracy(self):
        for i in (0,1):
            self.session["rows"][i]["flags"] = ["background"]
        raw = self.session["rows"][5]
        raw["environment"][0] += 1
        result = self.score()
        self.assertEqual(len(result["device_strata"]),2)
        self.assertIsNone(result["trace"][3]["baseline_reference_ms"])
        self.assertIsNone(result["search"]["precise"]["baseline_difference_ms"]["median"])
        c = result["contrasts"][0]
        self.assertIsNotNone(c["accuracy"]["reference"])
        self.assertIsNone(c["log_response_ms"]["reference"])
        self.assertEqual(len(c["log_correct_ms"]["blocks"]),1)


def call(*args, code=0):
    buf = StringIO()
    with redirect_stdout(buf), redirect_stderr(StringIO()):
        actual = main(["study", *map(str,args),"--json"])
    if actual!=code:
        raise AssertionError((args, actual, buf.getvalue()[:380]))
    return json.loads(buf.getvalue())


class LocalCommands(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root/"test"/"state"
        self.home.mkdir(parents=True)
        config = patch.object(corpus,"VALIDATION",self.root)
        config.start()
        self.addCleanup(config.stop)
        self.folder = self.home/"demo"

    def prepare(self):
        result = call("behavior-plan","--run",self.folder,"--replay")
        self.assertTrue(result["independent_replay"])
        self.plan,self.reader = behavior.restore(self.folder,result["run_sha256"])
        return ["--run",self.folder,"--expect-run-sha256",result["run_sha256"]]

    def test_cli_projections_and_access_modes(self):
        args = self.prepare()
        self.assertEqual((self.folder.stat().st_mode & 0o777),0o700)
        for f in self.folder.iterdir():
            self.assertEqual((f.stat().st_mode & 0o777),0o600)
        answers = self.home/"answers.json"
        answers.write_text(json.dumps(synthetic(self.plan)))
        file = self.home/"conclusions.json"
        cmd = ["behavior-score",*args,"--answers",answers,"--output",file]
        call(*cmd,code=2)
        self.assertFalse(file.exists())
        log = call(*cmd,"--rehearsal")
        self.assertNotIn("trace",log)
        self.assertEqual(log["origin"],"rehearsal")
        self.assertEqual((file.stat().st_mode & 0o777),0o600)
        scored = decode(read(file))
        signature = scored.pop("fingerprint")
        self.assertEqual(signature,digest(scored))
        self.assertEqual(scored,analysis.score(self.plan,decode(read(answers))))
        call(*cmd,"--rehearsal",code=2)
        call("behavior-plan","--run",self.folder,code=2)
        call("behavior-collect",*args,"--seconds",3601,"--output",self.home/"large.json",code=2)

    def test_wrong_pin_modified_content_and_html_refused(self):
        tokens = self.prepare()
        sig = tokens[-1]
        with self.assertRaises(ValueError):
            behavior.restore(self.folder,"0"*64)
        for field in ("seed","trials","limits","protocol"):
            updated = deepcopy(self.plan)
            if field=="seed":
                updated[field] += 1
            elif field=="trials":
                updated[field][-1]["evidence"]["link_side"] = "?"
            else:
                updated[field]["modified"] = True
            (self.folder/"plan.json").write_text(json.dumps(updated))
            with self.assertRaises(ValueError):
                behavior.restore(self.folder,sig)
        (self.folder/"plan.json").write_text(json.dumps(self.plan))
        (self.folder/"reader.html").write_bytes(self.reader+b" ")
        with self.assertRaises(ValueError):
            behavior.restore(self.folder,sig)

    def test_forbid_symlinks_out_of_tree_and_duplicate_keys(self):
        for location in (self.root/"out",self.home/"x"/"nested"):
            call("behavior-plan","--run",location,code=2)
        self.folder.symlink_to(self.home/"missing")
        call("behavior-plan","--run",self.folder,code=2)
        source = self.home/"input.json"
        source.write_text(json.dumps(statements()))
        output = self.home/"result.json"
        summary = call("relation-compare","--input",source,"--output",output)
        self.assertNotIn("task",summary)
        self.assertEqual(summary["net_goal_bounds"],[1.,1.])
        self.assertEqual(decode(read(output))["facts"],statements()["facts"])
        dest = self.home/"bad.json"
        alias = self.home/"alias.json"
        alias.symlink_to(source)
        call("relation-compare","--input",alias,"--output",dest,code=2)
        call("relation-compare","--input",source,"--output",alias,code=2)
        source.write_text('{"key":1,"key":2}')
        call("relation-compare","--input",source,"--output",dest,code=2)
        self.assertFalse(dest.exists())

    def test_rehearsal_server_only_explicit_same_origin_submission(self):
        self.prepare()
        path = self.home/"submitted.json"
        server = collector.Collector(self.plan,self.reader,path,True)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, args=(.02,),daemon=True)
        thread.start()
        self.addCleanup(thread.join,3)
        self.addCleanup(server.shutdown)
        self.assertEqual(server.server_address[0],"127.0.0.1")
        session = synthetic(self.plan)
        payload = json.dumps(session).encode()

        def visit(code, method="POST", route=None, body=payload, extra=None):
            sock = HTTPConnection("127.0.0.1",server.server_port,timeout=3)
            try:
                headers = {"Origin":"http://"+server.host,"Content-Type":"application/json"}
                sock.request(method, route or server.route, body if method=="POST" else None,
                             {**headers,**(extra or {})})
                response = sock.getresponse()
                self.assertEqual(response.status,code)
                self.assertEqual(response.headers["Cache-Control"],"no-store")
                return response.read()
            finally:
                sock.close()

        self.assertEqual(visit(200,method="GET"),self.reader)
        visit(404,method="GET",route="/")
        visit(404,method="GET",route=server.route+"?trace")
        visit(403,extra={"Host":"localhost"})
        visit(403,extra={"Origin":"null"})
        visit(403,extra={"Content-Type":"text/plain"})
        visit(403,route="/")
        visit(422,body=b"{}")
        visit(422,body=json.dumps({**session,"origin":"reader"}).encode())
        self.assertFalse(path.exists())
        ack = decode(visit(200))
        self.assertEqual(ack,{"status":"saved","exposed":21,"id":digest(session)[:12]})
        self.assertEqual(decode(read(path)),session)
        visit(403)
        visit(404,method="GET")
        self.assertEqual(decode(read(path)),session)

    def test_receipt_deadline_applies_during_processing_and_saving(self):
        self.prepare()
        session = synthetic(self.plan)
        payload = json.dumps(session).encode()

        class Clock:
            now = 10.0
            def __call__(self):
                return self.now

        original_fsync = _publish.os.fsync
        for stage in ("check", "write"):
            with self.subTest(stage=stage):
                clock = Clock()
                path = self.home / ("expired-" + stage + ".json")
                def slow_check(_plan, _session):
                    clock.now = 101.5
                    return 21
                def slow_fsync(fd):
                    original_fsync(fd)
                    clock.now = 101.5

                server = collector.Collector(
                    self.plan, self.reader, path, True,
                    check_session=slow_check if stage == "check" else None,
                )
                server.deadline = 101.0
                patches = [patch.object(collector, "monotonic", clock)]
                if stage == "write":
                    patches.append(patch.object(_publish.os, "fsync", slow_fsync))
                for item in patches:
                    item.start()
                thread = Thread(target=server.serve_forever, args=(.02,), daemon=True)
                thread.start()
                try:
                    sock = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    try:
                        sock.request("POST", server.route, payload, {
                            "Origin": "http://" + server.host, "Content-Type": "application/json"})
                        response = sock.getresponse()
                        self.assertEqual(response.status, 408)
                        response.read()
                    finally:
                        sock.close()
                    self.assertIsNone(server.saved)
                    self.assertFalse(path.exists())
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(3)
                    for item in patches:
                        item.stop()

    def test_expiry_does_not_manufacture_answers(self):
        plan,reader = behavior.materialize(1000,0)
        dest = self.home/"expired.json"
        with patch.object(collector,"monotonic",side_effect=[10.,12.]),redirect_stderr(StringIO()):
            with self.assertRaisesRegex(ValueError,"expired"):
                collector.collect(plan,reader,dest,1,True)
        self.assertFalse(dest.exists())

    def test_trickling_headers_and_body_cannot_extend_the_collection_window(self):
        self.prepare()
        make_server = collector.Collector
        for phase in ("headers", "body"):
            with self.subTest(phase=phase):
                ready, finished = Event(), Event()
                servers, errors = [], []
                output = self.home / (phase + ".json")

                def capture_server(*args, **kwargs):
                    server = make_server(*args, **kwargs)
                    servers.append(server)
                    ready.set()
                    return server

                def collect():
                    try:
                        collector.collect(self.plan, self.reader, output, 1, True)
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        finished.set()

                with patch.object(collector, "Collector", side_effect=capture_server), redirect_stderr(StringIO()):
                    worker = Thread(target=collect, daemon=True)
                    worker.start()
                    try:
                        self.assertTrue(ready.wait(2))
                        server, = servers
                        with create_connection(server.server_address, timeout=1) as connection:
                            headers = (f"POST {server.route} HTTP/1.0\r\nHost: {server.host}\r\n"
                                       f"Origin: http://{server.host}\r\nContent-Type: application/json\r\n"
                                       "Content-Length: 1000\r\n")
                            connection.sendall((headers + ("\r\n" if phase == "body" else "X-Drip: ")).encode())
                            until = monotonic() + 1.7
                            while monotonic() < until and not finished.wait(.035):
                                try:
                                    connection.sendall(b"x")
                                except OSError:
                                    break
                            self.assertTrue(finished.wait(.1), "The open request extended the deadline")
                    finally:
                        worker.join(4)
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], ValueError)
                self.assertIn("expired", str(errors[0]))
                self.assertFalse(output.exists())


class ConfiguredLinter(unittest.TestCase):
    def test_study_uses_configured_linter_environment(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            python = bin_dir / "python"
            python.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "packets = json.load(sys.stdin)\n"
                "print(json.dumps([{'status': 'preview', 'call_count': 0,\n"
                "  'keys': ['k%d' % j for j in range(len(packet['items']))],\n"
                "  'requests': [{'packet': i}],\n"
                "  'request_sha256': '%064x' % (i + 1), 'model': 'fake-model'}\n"
                "  for i, packet in enumerate(packets)]))\n"
            )
            python.chmod(0o755)
            linter = bin_dir / "math-agent-linter"
            linter.write_text("#!/bin/sh\nexit 0\n")
            linter.chmod(0o755)
            left, right = root / "left.txt", root / "right.txt"
            left.write_text("A short synthetic passage.")
            right.write_text("A different synthetic passage.")
            out, err = StringIO(), StringIO()
            with patch.dict(os.environ, {"MATH_RUNNER_MATH_LINTER_BIN": str(linter)}), \
                 redirect_stdout(out), redirect_stderr(err):
                code = main(["study", "compare", str(left), str(right), "--json"])
            self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "preview")
            self.assertEqual(report["model"], "fake-model")


class PrivateTransport(unittest.TestCase):
    def setUp(self):
        self.phone = {"HostName":"Personal_iPhone","OS":"iOS","UserID":234,"Online":True,
                      "TailscaleIPs":["100.64.0.42","fd7a:115c:a1e0::10"]}
        self.status = {"BackendState":"Running",
                       "Self":{"Online":True,"UserID":234,"TailscaleIPs":["100.64.0.24"]},
                       "Peer":{"a":self.phone}}

    def test_offline_shared_and_tablet_are_never_destinations(self):
        peers = self.status["Peer"]
        peers["b"] = {**self.phone,"HostName":"Tablet_iPad"}
        peers["c"] = {**self.phone,"UserID":235}
        peers["d"] = {**self.phone,"Online":False}
        self.assertEqual(collector.iphone_pair(self.status),("100.64.0.24","100.64.0.42"))
        del peers["a"]
        with self.assertRaises(ValueError):
            collector.iphone_pair(self.status)

    def test_ambiguous_or_unavailable_fails_closed(self):
        for mod in ({"BackendState":"Stopped"},{"Peer":{}},{"Self":{}},
                    {"Peer":{"a":self.phone,"b":{**self.phone,"HostName":"iPhone-mini"}}}):
            with self.assertRaises(ValueError):
                collector.iphone_pair({**self.status,**mod})
        for key,values in (("Self",["0.0.0.0"]), ("Self",["127.0.0.1"]), ("Self",["192.168.1.2"]),
                           ("a",["100.64.0.24"]), ("a",["100.64.0.4","100.80.0.1"]),
                           ("a",["100.128.0.1"]), ("a",[])):
            data = deepcopy(self.status)
            (data[key] if key=="Self" else data["Peer"][key])["TailscaleIPs"] = values
            with self.assertRaises(ValueError):
                collector.iphone_pair(data)
        with patch.object(collector.subprocess,"run",side_effect=OSError):
            with self.assertRaises(ValueError):
                collector.tailnet()

    def test_opt_in_source_restriction_without_real_tailnet(self):
        with patch.object(collector,"tailnet",return_value=("127.0.0.1","100.64.0.42")) as lookup:
            with collector.Collector({},b"",None,False) as default:
                lookup.assert_not_called()
                self.assertFalse(default.verify_request(None,("100.64.0.42",10)))
            with collector.Collector({},b"",None,False,True) as live:
                self.assertTrue(live.verify_request(None,("100.64.0.42",10)))
                self.assertFalse(live.verify_request(None,("100.64.0.41",10)))
                self.assertFalse(live.verify_request(None,("127.0.0.1",10)))
            with collector.Collector({},b"",None,True,True) as rehearsal:
                self.assertTrue(rehearsal.verify_request(None,("127.0.0.1",10)))
                self.assertFalse(rehearsal.verify_request(None,("100.64.0.42",10)))

    def test_default_calibration_and_collision_seed_distinct(self):
        for seed in (design.SEED,65):
            p = design.make(seed)
            keys = [tuple(q["key"]) for q in p["trials"][:3]]
            self.assertEqual(len(set(keys)),3)
            self.assertEqual(keys[:2],[(1,2),(5,6)] if seed==design.SEED else
                             [tuple(t["key"]) for t in design.make(seed)["trials"][:2]])


class ReadingWithoutTasks(unittest.TestCase):
    def setUp(self):
        from math_runner.study import reading
        self.reading = reading
        case = next(t for t in bank.catalogue() if t["id"]=="Dilation")
        self.pair = bank.contrast(case,"repeat","link")
        self.pair.update(task="Read the two scale factors.", goals=["core","link"])

    def single(self,rows):
        data = {k:v for k,v in self.pair.items() if k not in ("a","b")}
        return self.reading.review({**data,"format":self.reading.SINGLE,"rows":rows})

    def test_equal_line_count_different_role_and_no_user_requests(self):
        result = self.reading.review(self.pair)
        a,b = result["passages"].values()
        self.assertEqual(a["not_explicit"],["link"])
        self.assertEqual(a["math_restatement_candidates"],[1])
        self.assertEqual(b["math_restatement_candidates"],[])
        self.assertEqual(b["formula_window"]["span_lines"],2)
        self.assertEqual(result["change"]["new_goal_links_in_math"],["link"])
        self.assertEqual(result["questions_presented"],0)
        self.assertFalse(any(result[k] for k in ("response_collection","effort_measured",
                                                 "gate_changed","preference_inferred","training_updates")))

    def test_compact_chain_and_first_tied_span(self):
        f = row("L′/L = k = √(S′/S)",("core","L′/L = k"),("link","k = √(S′/S)"))
        r = self.single([*self.pair["b"],f,f])
        p = r["passages"]["passage"]
        self.assertEqual(p["goal_window"],{"first_line":2,"last_line":2,"span_lines":1,
                                           "lines_without_goal_evidence":[]})
        self.assertIsNone(r["change"])

    def test_role_of_assumptions_and_formula_conversion(self):
        base = row("L′/L = k","core")
        note = row("Area increases by the square of the scale factor.","link",mode="prose")
        a = self.single([base,note])["passages"]["passage"]
        self.assertEqual(a["goals_only_in_prose"],["link"])
        self.assertEqual(a["not_explicit"],[])
        self.assertIsNone(a["formula_window"])
        b = self.single([base,note,row("S′/S = k²","link")])["passages"]["passage"]
        self.assertEqual(b["line_evidence"][2]["first_formula_after_prose"],["link"])
        self.assertEqual(b["math_restatement_candidates"],[])
        self.assertFalse(b["suggestions"])
        self.pair["facts"]["link"][0] = "justifies"
        self.assertFalse(self.single([base,note])["passages"]["passage"]["suggestions"])

    def test_unreviewed_stays_unknown(self):
        p = self.single([self.pair["a"][0], row("?",unreviewed=True)])["passages"]["passage"]
        self.assertIsNone(p["not_explicit"])
        self.assertEqual(p["unresolved"],["link"])
        self.assertEqual(len(p["suggestions"]),1)
        self.assertEqual(p["suggestions"][0]["action"],"review_unannotated_lines_first")
        self.assertIsNone(p["line_evidence"][1]["relations"])

    def test_distance_is_source_only(self):
        a,b = self.pair["b"]
        gap = row("An additional observation.",mode="prose")
        p = self.single([a,gap,gap,b])["passages"]["passage"]
        self.assertEqual(p["formula_window"]["lines_without_goal_evidence"],[1,2])
        self.assertEqual(p["goal_window"]["span_lines"],4)
        self.assertEqual(p["suggestions"][0]["evidence"],[1,2])
        self.assertIsNone(self.single([gap])["passages"]["passage"]["goal_window"])

    def test_stale_source_and_invalid_schema_refused(self):
        self.pair["a"][0]["text"] = "modified"
        with self.assertRaises(ValueError):
            self.reading.review(self.pair)
        with self.assertRaises(ValueError):
            self.reading.review({**self.pair,"format":self.reading.SINGLE})

    def test_cli_private_and_task_free(self):
        with TemporaryDirectory() as tmp, patch.object(corpus,"VALIDATION",Path(tmp).resolve()):
            home = Path(tmp).resolve()/"only"/"state"
            home.mkdir(parents=True)
            source,out = home/"entry.json",home/"findings.json"
            source.write_text(json.dumps(self.pair))
            args = ["reading-review","--input",source,"--output",out]
            with patch.object(collector,"collect",side_effect=AssertionError("Unexpected collection")):
                result = call(*args)
                call(*args,code=2)
                call(*args[:-1],home.parent/"bad.json",code=2)
            self.assertEqual(result["questions_presented"],0)
            self.assertNotIn("task",result)
            self.assertEqual(out.stat().st_mode & 0o777,0o600)
            self.assertEqual(result["fingerprint"],digest(self.reading.review(self.pair)))
