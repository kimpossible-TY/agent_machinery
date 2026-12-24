"""Rebuild three explanation sheets and verify the private, combined comparison PDFs."""
from argparse import ArgumentParser
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from verify import CONFIG, STATE, MANUSCRIPTS, folder, load
from math_runner.personalize import bundle, explain, geometry, render
from math_runner.study.active import plans
from math_runner.study.corpus.verify import require
from math_runner.study.files import digest, read
from math_runner.study.learning import _bytes, _write


def sheets(tag):
    pins = load(folder(tag + "-choices.json"))["results"]
    pages = {t: [] for t in render.THEMES}
    measurements = {}
    for fam in MANUSCRIPTS:
        name = tag + "-" + fam
        base = folder(name)
        plan = load(base/"plan.json")
        decision, _ = bundle.replay(CONFIG, folder(name+"-decision.json"), pins[fam]["pin"])
        report = folder(name + "-report")
        manifest = load(report/"manifest.json")
        require(manifest.pop("fingerprint") == digest(manifest) and manifest["decision"] == decision["fingerprint"],
                "Review the report binding")
        raw = read(report/"comparison.typ")
        data = geometry.report(plan, base)
        require(data == manifest["geometry"] and data["used_in_utility"] is False, "Changed geometry")
        require(digest(raw) == manifest["source"] and raw == explain.sheet(plan, decision, data),
                "Changed explanation")
        observed = {}
        for op, pair in data["measurements"].items():
            light, dark = pair["light"], pair["dark"]
            require(light and light == dark and light["equals_gap_mm"] is not None, "Inspect the two layouts")
            observed[op] = [light["equals_gap_mm"], light["display_width_mm"]]
        require(observed["original"][0] > observed["recall"][0] and observed["original"][1] < observed["recall"][1],
                "This fixture changed its previously measured tradeoff")
        measurements[fam] = observed
        rebuilt, _ = render.compile_pair(CONFIG, {}, raw, False, STATE)
        require(render.distinct(rebuilt), "Expected two valid proofs")
        for t in render.THEMES:
            path = report/(t+".pdf")
            saved = manifest["previews"][t]
            require(saved["sha256"] == digest(read(path)) and saved["visual"]["pages"] == 1 and
                    saved["visual"] == render.inspect_pdf(path) == rebuilt[t]["visual"], "Sheet differs")
            pages[t].append(path)
    return pages, measurements


def collect(tag, replay):
    pages, measurements = sheets(tag)
    prefix = "overview" if tag == "release" else tag + "-overview"
    summary = folder(prefix + ".json")
    values, hashes = {}, {}
    with TemporaryDirectory(dir=STATE) as d:
        for theme in render.THEMES:
            dest = STATE/(prefix + "-" + theme + ".pdf")
            temporary = Path(d)/dest.name
            subprocess.run(["pdfunite", *pages[theme], temporary], check=True, timeout=60)
            if not replay:
                _write(dest, read(temporary))
            hashes[theme] = digest(read(dest))
            values[theme] = render.inspect_pdf(dest)
            require(values[theme] == render.inspect_pdf(temporary) and values[theme]["pages"] == len(MANUSCRIPTS),
                    "Changed sheet order or appearance")
    require(render.visible_pair(values), "Combined PDFs mismatch")
    check = plans.seal(dict(tag=tag, geometry=measurements, pdf=hashes, visual=values,
                            calls=0, reports=len(MANUSCRIPTS)))
    if replay:
        require(load(summary) == check, "Changed comparison set")
    else:
        _write(summary, _bytes(check))
    print(check["fingerprint"], measurements)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--tag", required=True)
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    collect(args.tag, args.replay)
