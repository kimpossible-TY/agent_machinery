"""Descriptive PDF geometry for an explanation. Never an input to the utility model."""
from __future__ import annotations

from math import dist, isfinite
import re
import subprocess
from unicodedata import normalize
from xml.etree import ElementTree

from ..study.corpus.syntax import local_file
from ..study.corpus.verify import require
from ..study.files import digest
from . import render

MM = 25.4 / 72
GREEK = dict(zip("alpha beta gamma delta epsilon theta kappa lambda mu nu xi pi rho sigma tau phi psi omega".split(),
                 "αβγδεθκλμνξπρστφψω", strict=True))


def _visible(text):
    # Deliberately non-injective. Only use a unique whole-line match and never infer an object.
    return "".join(normalize("NFKC", text).split()).replace("−", "-").replace("′", "'")


def _expected(body):
    return _visible(re.sub("[a-z]+", lambda m: GREEK.get(m[0], m[0]), body).replace("_", "").replace("^", ""))


def _lines(xml):
    for page_no, page in enumerate(ElementTree.fromstring(xml).findall(".//{*}page"), 1):
        for line in page.findall(".//{*}line"):
            words = line.findall("{*}word")
            glyphs = [_visible("".join(w.itertext())) for w in words]
            if "=" not in "".join(glyphs):
                continue
            values = [(float(w.attrib["xMin"]), float(w.attrib["yMin"]),
                       float(w.attrib["xMax"]), float(w.attrib["yMax"])) for w in words]
            if not all(isfinite(x) for row in values for x in row):
                raise ValueError("Nonfinite word coordinate")
            signs = [((x+u)/2, (y+v)/2) for g, (x,y,u,v) in zip(glyphs, values) if g == "="]
            yield ("".join(glyphs), page_no, min(t[0] for t in values), max(t[2] for t in values), signs)


def _extract(xml, premise, conclusion, op):
    rows = list(_lines(xml))
    a, b = _expected(premise), _expected(conclusion)
    recall = op == "recall"
    copy = "(" + a + ")"
    # Poppler can split a display at a quad. Never join separate rows by text alone.
    first, = [row for row in rows if row[0] == a]
    last, = [row for row in rows if row[0] == b or (recall and row[0] == b + copy)]
    if first == last or len(first[4]) != 1 or len(last[4]) != last[0].count("="):
        return None
    before, target = first[4][0], last[4][0]
    if first[1] > last[1] or (first[1] == last[1] and before[1] >= target[1]):
        return None
    right = last[3]
    origin, ref_page = before, first[1]
    if recall:
        if last[0] == b:
            side, = [row for row in rows if row[0] == copy and row[1] == last[1]
                     and row[2] >= right and len(row[4]) == 1 and abs(row[4][0][1] - target[1]) <= 1]
            right = side[3]
            origin = side[4][0]
        else:
            origin = last[4][-1]
        if origin[0] <= target[0] or abs(origin[1] - target[1]) > 1:
            return None
        ref_page = last[1]
    return {"first_page": first[1], "target_page": last[1], "reference_page": ref_page,
            "reference": "adjacent_copy" if recall else "earlier_equation",
            "equals_gap_mm": round(dist(target, origin)*MM, 3) if ref_page == last[1] else None,
            "display_width_mm": round((right-last[2])*MM, 3)}


def locate(pdf, premise, conclusion, operation):
    """Return no location for missing, ambiguous, fragmented or unexpected output."""
    try:
        proc = subprocess.run(["pdftotext", "-bbox-layout", "-", "-"], input=pdf,
                              capture_output=True, timeout=45)
        if not proc.returncode and len(proc.stdout) <= 32 << 20:
            return _extract(proc.stdout, premise, conclusion, operation)
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError, KeyError, ElementTree.ParseError):
        pass
    return None


def report(plan, folder):
    a, b = (plan["site"][k]["body"] for k in ("premise", "at"))
    result = {}
    for op, pair in plan["renderings"].items():
        conclusion = b
        if op == "bridge":
            middle = plan["candidates"][op]["change"]["witness"]["middle"]
            conclusion = b.replace("=", "= " + middle + " =")
        positions = {}
        for theme, proof in pair.items():
            positions[theme] = None
            if proof["status"] == "compiled":
                raw = local_file(folder, op + "-" + theme + ".pdf", render.LIMIT)
                require(digest(raw) == proof["sha256"], "Changed proof during layout measurement")
                positions[theme] = locate(raw, a, conclusion, op)
        result[op] = positions
    return {"basis": "unique_normalized_line_match", "used_in_utility": False, "measurements": result}
