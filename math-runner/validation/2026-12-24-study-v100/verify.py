"""Reproduce native comparisons. Never edit a project or invoke a live semantic model."""
from __future__ import annotations

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import subprocess

from cases import HERE, MANUSCRIPTS, manuscript
from math_runner import gate
from math_runner.config import MathRunnerConfig
from math_runner.personalize import bundle, render, scope_args, source
from math_runner.study.active import plans
from math_runner.study.corpus import _directory
from math_runner.study.corpus.verify import require
from math_runner.study.files import decode, digest, read
from math_runner._publish import json_bytes, publish_bytes

STATE = HERE / "state"
PRIOR = HERE.parent / "2026-12-24-study-v017" / "state"
CONFIG = MathRunnerConfig.from_env(state_dir=STATE/"run", db_path=STATE/"db.sqlite")
BOOK = b'''#let night = sys.inputs.at("theme", default: "light") == "dark"
#set page(fill: if night {rgb("#14212e")} else {white})
#set text(fill: if night {rgb("#f2f6ff")} else {rgb("#172535")})
#include "chapter.typ"
'''


def load(path):
    return decode(read(path, 8 << 20))


def ledgers(phase):
    records = []
    if phase in ("initial", "later"):
        records.append([str(PRIOR/"update.json"), load(PRIOR/"observed.json")["update_sha256"]])
    if phase == "later":
        from reading import check
        require(check(STATE, True, replay=True) == load(STATE/"outcome.json"), "Recheck the voluntary follow-up")
        records.append([str(STATE/"observed.json"), load(STATE/"receipt.json")["update_sha256"]])
    return records


def folder(tag):
    require(re.fullmatch(r"[a-z][a-z0-9-]{0,63}(?:\.json)?", tag), "Use a simple local tag")
    return _directory(STATE/tag)


def prepare(tag, phase):
    records = ledgers(phase)
    results = {}
    for family, case in MANUSCRIPTS.items():
        name = tag + "-" + family
        work = folder(name + "-repo")
        work.mkdir(mode=0o700, parents=True)
        sample, spec = manuscript(family)
        project = family == "optical-phase"
        if project:
            publish_bytes(work/"main.typ", BOOK)
        target = work/"chapter.typ"
        draft = work/"draft.typ" if case["draft"] else None
        publish_bytes(draft or target, sample)
        section = case["scope"] == "section"
        scope = scope_args(None, None if section else "S01", section)
        dest = folder(name)
        result = bundle.create(CONFIG, target, draft, work, scope, spec, records, project, dest)
        require(set(result["compiled_both"]) == {"original", *source.OPS}, "Inspect the previews for " + family)
        results[family] = result["plan_sha256"]
        require(read(draft or target) == sample and target.exists() != bool(draft), "Source mutation")
    publish_bytes(folder(tag + "-pins.json"), json_bytes({"phase": phase, "pins": results}))
    return results


def offline(plan, folder, op):
    path = folder/(op+".typ")
    b = plan["binding"]
    kwargs = dict(b["scope_args"])
    if plan["project_render"]:
        kwargs.update(repo_root_arg=b["repo"], replace_in_repo="chapter.typ")
    else:
        kwargs.update(repo_root_arg=str(folder.resolve()))
    report = gate.run_gate(CONFIG, path, **kwargs, check_compile=True, dry_run=True)
    require(report["dry_run"] and report["passed"] and not report["gemini_api_called"]
            and report["compile_check"]["passed"]
            and report["compile_check"]["target_sha256"] == plan["candidates"][op]["sha256"],
            "Local gate failed for " + str(path))
    return {"sha256": report["compile_check"]["target_sha256"], "local": True,
            "semantic": "dry_run", "calls": 0, "warning_count": report["warning_count"]}


def inspect(tag, rerender, check_gate):
    fixed = load(folder(tag + "-pins.json"))
    data = {}
    jobs = []
    for fam, case in MANUSCRIPTS.items():
        directory = folder(tag + "-" + fam)
        plan, files, _ = bundle.restore(CONFIG, directory, fixed["pins"][fam])
        raw, spec = manuscript(fam)
        require(raw == files["original.typ"] and plan["spec"] == spec, "Unrecognized example")
        require(ledgers(fixed["phase"]) == plan["evidence"]["observations"], "Different evidence batch")
        data[fam] = {}
        for op, row in plan["candidates"].items():
            b = plan["binding"]
            raw_variant = files[op+".typ"]
            if op == "bridge":
                require(row["change"]["witness"]["middle"] == case["middle"],
                        "Different intermediate equality")
            if op != "original":
                require(row["change"]["roundtrip_sha256"] == digest(raw), "Irreversible edit")
            pair = plan["renderings"][op]
            require(render.distinct(pair), "Check visible theme difference")
            if rerender:
                rebuilt, _ = render.compile_pair(CONFIG, b, raw_variant, plan["project_render"], STATE)
                require(all(rebuilt[t]["visual"] == pair[t]["visual"] for t in render.THEMES),
                        "Rerendered text or picture differs")
            for theme, report in pair.items():
                pdf = read(directory / (op + "-" + theme + ".pdf"), render.LIMIT)
                require(digest(pdf) == report["sha256"], "Changed preview PDF")
                actual = render.inspect_pdf(pdf)
                require(report["visual"] == actual and actual["pages"] == 1, "Unexpected page")
                text = subprocess.check_output(["pdftotext", "-layout", "-", "-"], input=pdf, timeout=60).decode()
                require("�" not in text and "Equation 1" in text and "(1)" in text and "(2)" in text,
                        "Lost references or glyphs")
            data[fam][op] = {"source": digest(raw_variant), "proof": digest(pair)}
            if check_gate:
                jobs.append((plan, directory, fam, op))
    if check_gate:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(offline, plan, directory, op): (fam, op) for plan, directory, fam, op in jobs}
            for f, (fam, op) in futures.items():
                data[fam][op]["gate"] = f.result()
    return plans.seal({"comparisons": data, "themes": 24, "gate_runs": len(jobs), "calls": 0})


def decisions(tag, save):
    pins = load(folder(tag + "-pins.json"))
    output = {}
    for fam in MANUSCRIPTS:
        name = tag + "-" + fam
        review = folder(name + "-review.json")
        decision = folder(name + "-decision.json")
        if save:
            bundle.decide(CONFIG, folder(name), pins["pins"][fam], review, None, None, decision)
        answer, selected = bundle.replay(CONFIG, decision, load(decision)["fingerprint"])
        require(answer["choice"] == "original" and selected == manuscript(fam)[0]
                and answer["model"]["reason"] == "insufficient_evidence", "Unexpected promotion")
        require(all(g["ok"] for g in answer["gates"].values()), "Incomplete manual review")
        output[fam] = {"pin": answer["fingerprint"], "status": answer["status"], "choice": answer["choice"],
                       "support": answer["support"], "comparisons": answer["model"]["comparisons"]}
    return plans.seal({"results": output, "kept": len(output), "calls": 0, "writes_to_manuscript": 0})


if __name__ == "__main__":
    cli = ArgumentParser()
    cli.add_argument("mode", choices=("prepare","inspect","decide","replay"))
    cli.add_argument("--phase", choices=("synthetic","initial","later"), default="synthetic")
    cli.add_argument("--tag", required=True)
    cli.add_argument("--rerender", action="store_true")
    opt = cli.parse_args()
    tag = opt.tag
    if opt.mode == "prepare":
        print(prepare(tag, opt.phase))
    elif opt.mode == "inspect":
        result = inspect(tag, opt.rerender, True)
        publish_bytes(folder(tag + "-offline.json"), json_bytes(result))
        print(result["fingerprint"])
    elif opt.mode == "decide":
        result = decisions(tag, True)
        publish_bytes(folder(tag + "-choices.json"), json_bytes(result))
        print(result["fingerprint"])
    else:
        actual = inspect(tag, opt.rerender, True)
        require(load(folder(tag + "-offline.json")) == actual, "Changed comparison")
        summary = decisions(tag, False)
        require(load(folder(tag + "-choices.json")) == summary, "Changed decision")
        print(json_bytes(dict(topics=summary["kept"], previews=actual["themes"],
                          gates=actual["gate_runs"], semantic_calls=0, replayed=True,
                          choices=summary["fingerprint"])).decode())
