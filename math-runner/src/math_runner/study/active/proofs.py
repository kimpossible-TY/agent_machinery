"""Render only rebuilt, quoted local snippets. A successful compile never certifies mathematics."""
from __future__ import annotations

import json
from pathlib import Path
import re
from subprocess import run, TimeoutExpired
from tempfile import TemporaryDirectory

from .. import corpus, paths
from ..corpus.syntax import local_file
from ..._storage import require
from ..files import decode, digest, read
from ..._publish import json_bytes, write
from . import local, plans

THEMES = ("light","dark")
CHECKS = ("math","argument","light","dark","reader")
HEADER = r'''#let dark = sys.inputs.at("theme", default: "light") == "dark"
#let ink = if dark { rgb("#f2f4fa") } else { rgb("#182637") }
#let mark = if dark { rgb("#7fead2") } else { rgb("#006856") }
#set page(width: 158mm, height: auto, margin: 14mm,
          fill: if dark {rgb("#101d29")} else {white})
#set text(font: ("STIX Two Text", "Apple SD Gothic Neo", "Libertinus Serif"), size: 12pt, fill: ink)
#set par(leading: .78em)
#let tag(body) = block(above: 1.2em, below: .5em, text(size: 10pt, fill: mark, weight: "bold", body))
#let lineq(body) = block(above: .52em, below: .52em, width: 100%, align(center, text(size: 14pt, body)))
#let cue(s) = highlight(fill: if dark {rgb("#223f3e")} else {rgb("#e4f1eb")}, text(fill: mark, weight: "semibold", s))
'''


def _quote(t):
    return json.dumps(t,ensure_ascii=False)


def _math(t):
    words = []
    for index,part in enumerate(t.split("~")):
        name = "cue" if index%2 else "text"
        for j,token in enumerate(re.split(r"([\^_]\{[^{}]+\})",part)):
            if token:
                expr = name+"("+_quote(token[2:-1] if j%2 else token)+")"
                if j%2:
                    expr = ("super" if token[0]=="^" else "sub")+"("+expr+")"
                words.append(expr)
    return " + ".join(words) or 'text("")'


def excerpt(entry,card):
    """The document is generated from the sealed article, not a supplied Typst program."""
    book = local.apply(entry["article"],card["patch"])
    blocks = {b["id"]:b for b in book["blocks"]}
    sites = [card["patch"]["site"]] if card["patch"] else entry["sites"]
    out = [HEADER,'#text(size: 10pt, fill: mark, '+_quote(card["id"]+"  /  "+card["operation"])+')',
           '#v(.6em)','#text(size: 18pt, weight: "bold", '+_quote(book["title"])+')']
    seen = set()
    for site in sites:
        for name in (site["target"],site["source"]):
            if name in seen:
                continue
            seen.add(name)
            b = blocks[name]
            out.append('#tag('+_quote(b["label"])+')')
            for index,(kind,text,*extra) in enumerate(b["items"]):
                if kind in ("eq","tail"):
                    copied = card["operation"]=="recall" and name==site["source"] and index==site["at"]
                    tag = 'text(size: 9pt, fill: mark, "앞 식   ") + ' if copied else ""
                    out.append("#lineq("+tag+_math(text)+")")
                elif kind=="p":
                    out.append("#par("+" + ".join(_math(t) if i%2 else "text("+_quote(t)+")"
                                                  for i,t in enumerate(text.split("$")))+")")
                elif kind=="ref":
                    out.append('#text(size: 10pt, fill: mark, '+_quote("↶ "+extra[0])+')')
    return ("\n".join(out)+"\n").encode()


def _compile(source,theme,folder):
    require(theme in THEMES,"Invalid theme")
    temp = folder/"snippet.typ"
    dest = folder/(theme+".pdf")
    if not temp.exists():
        write(temp,source)
    try:
        proc = run(["typst","compile","--root",str(folder),"--creation-timestamp","1735689600",
                    "--input","theme="+theme,"--diagnostic-format","short",str(temp),str(dest)],
                   capture_output=True,timeout=30,cwd=folder)
    except (OSError,TimeoutExpired) as exc:
        raise ValueError("Cannot run the local Typst compiler") from exc
    if proc.returncode or proc.stderr.strip():
        return None,{"result":"compile_error" if proc.returncode else "compiler_warning",
                     "diagnostic_sha256":digest(proc.stderr)}
    pdf = read(dest,4<<20)
    require(pdf.startswith(b"%PDF-"),"Bad compiler output")
    return pdf,{"result":"compiled","sha256":digest(pdf)}


def compile_all(run_dir,plan,dest):
    dest = corpus._directory(dest)
    require(not dest.exists(),"Choose a new proofs directory")
    dest.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
    files,rows = {},{}
    for entry,card in plans.cards(plan):
        k = card["id"]
        source = excerpt(entry,card)
        require(digest(source)==card["typ_sha256"],"Stale proof source")
        outputs = {}
        with TemporaryDirectory(dir=dest.parent,prefix=".proof-") as folder:
            for theme in THEMES:
                pdf,outputs[theme] = _compile(source,theme,Path(folder).resolve())
                if pdf is not None:
                    files[k+"-"+theme+".pdf"] = pdf
        rows[k] = {"reader":card["html_sha256"],"source":card["typ_sha256"],"themes":outputs}
    data = plans.seal({"format":"math-local-proof-v1","run":plans.pin(dest,run_dir),
                       "plan":plan["fingerprint"],"cards":rows})
    files["proof.json"] = json_bytes(data)
    files["review-template.json"] = json_bytes({"format":"math-local-review-v1","proofs":dest.name,
          "proof_sha256":data["fingerprint"],"checks":{
              k:{"proof":digest(v),"note":"","results":dict.fromkeys(CHECKS)} for k,v in rows.items()}})
    plans.publish(dest,files)
    return data


def verify(run_dir,plan,review_path):
    """Block on missing evidence. Manual judgments are visible, not inferred from hashes."""
    name = plans.pin(run_dir,review_path)
    review = paths._load(review_path)
    require(set(review)=={"format","proofs","proof_sha256","checks"}
            and review["format"]=="math-local-review-v1","Invalid review")
    folder = plans.sibling(run_dir,review["proofs"])
    data = decode(local_file(folder,"proof.json"))
    stamp = data.pop("fingerprint")
    ids = {c["id"] for _,c in plans.cards(plan)}
    require(digest(data)==stamp==review["proof_sha256"] and data["format"]=="math-local-proof-v1"
            and data["plan"]==plan["fingerprint"] and data["run"]==run_dir.name
            and set(review["checks"])==set(data["cards"])==ids,"Stale or incomplete proof list")
    gates = {}
    for _,card in plans.cards(plan):
        key = card["id"]
        row = data["cards"][key]
        check = review["checks"][key]
        require(set(check)=={"proof","note","results"} and check["proof"]==digest(row)
                and row["source"]==card["typ_sha256"] and row["reader"]==card["html_sha256"]
                and set(row["themes"])==set(THEMES) and set(check["results"])==set(CHECKS)
                and type(check["note"]) is str and len(check["note"])<=1200
                and all(v is None or type(v) is bool for v in check["results"].values()),"Review mismatch")
        blocked = [k for k in CHECKS if check["results"][k] is not True]
        if not check["note"].strip():
            blocked.append("review_note")
        for theme in THEMES:
            result = row["themes"][theme]
            if result["result"]!="compiled":
                blocked.append("compile_"+theme)
                continue
            pdf = local_file(folder,key+"-"+theme+".pdf",4<<20)
            require(pdf.startswith(b"%PDF-") and digest(pdf)==result["sha256"],"Changed proof PDF")
        gates[key] = {"ok":not blocked,"blocked":blocked,"note":check["note"]}
    return {"name":name,"sha256":digest(review),"proofs":stamp,"gates":gates}
