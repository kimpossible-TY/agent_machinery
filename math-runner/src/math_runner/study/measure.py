"""Observable source and PDF features. Never interpret ratios as quality scores."""
from __future__ import annotations

from bisect import bisect_right
from math import isfinite
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

from ..typst_scope import parse_line_range
from .files import decode, digest, read


def _run(cmd, data, message):
    try:
        p = subprocess.run(cmd, input=data, capture_output=True, timeout=25, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(message) from exc
    if p.returncode:
        raise ValueError(message)
    return p.stdout


def pdf_word_box(word):
    box = tuple(float(word.get(key, "nan")) for key in ("xMin", "yMin", "xMax", "yMax"))
    x_min, y_min, x_max, y_max = box
    if not all(isfinite(value) for value in box) or x_min > x_max or y_min > y_max:
        raise ValueError("Invalid PDF word geometry")
    return box


def pdf_pages(xml):
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError("Invalid PDF box data") from exc
    pages = root.findall(".//{*}page")
    if not pages:
        raise ValueError("PDF has no pages")
    for page in pages:
        width, height = float(page.get("width","nan")), float(page.get("height","nan"))
        if not all(isfinite(d) and d>0 for d in (width,height)):
            raise ValueError("Invalid PDF page geometry")
        yield page, width, height


def parse_pdf_boxes(xml):
    """Shared Poppler box validation for every PDF geometry and visual comparison."""
    pages, layout = [], []
    for page, width, height in pdf_pages(xml):
        words = page.findall(".//{*}word")
        line, outside = [], 0
        for w in words:
            a,b,c,d = pdf_word_box(w)
            outside += int(a < -.5 or b < -.5 or c > width+.5 or d > height+.5)
            line.append(((a,b,c,d),w.text or ""))
        layout.append(line)
        pages.append({"width_pt": width, "height_pt": height, "word_boxes": len(words),
                      "outside_page": outside})
    return pages, layout


def pdf_document(data):
    """Use the same bytes for the digest, the page summary and optional anchor lookup."""
    if not data.startswith(b"%PDF-"):
        raise ValueError("Expected a PDF")
    xml = _run(["pdftotext", "-bbox", "-", "-"], data, "Cannot extract PDF boxes with pdftotext")
    pages, layout = parse_pdf_boxes(xml)
    return ({"sha256": digest(data), "page_count": len(pages), "pages": pages,
             "source_correspondence_verified": False}, layout)


def pdf_features(path):
    return pdf_document(read(path,64 << 20))[0]


def measure(source, syntax_dir, lines=None, problem_anchor=None, *, writing=False, steps=None,
            structure=False, relations=None, findings_sink=None):
    raw = source.encode()
    if not raw or len(raw) > 1 << 20:
        raise ValueError("Expected nonempty Typst input of at most 1 MiB")
    starts = [0] + [m.end() for m in re.finditer(b"\n", raw)]
    count = len(starts)-int(raw.endswith(b"\n"))
    lo, hi = parse_line_range(lines) or (1, count)
    if hi > count:
        raise ValueError("Line range outside Typst source")
    anchor = None
    if problem_anchor is not None:
        needle = problem_anchor.encode()
        begin = starts[lo-1]
        stop = starts[hi] if hi < len(starts) else len(raw)
        anchor = raw.find(needle, begin, stop)
        if not needle.strip() or anchor < 0 or raw.find(needle, anchor+1, stop) >= 0:
            raise ValueError("Use a unique literal problem anchor in the selected source")
    events = decode(_run([sys.executable, "-IB", str(Path(__file__).with_name("_syntax.py")),
                          str(syntax_dir)], raw, "Check Typst syntax and the typst-lint syntax adapter"))
    spans = []
    marker = first_subsection = None
    problem = None
    active = []

    def flush():
        nonlocal marker
        if not active and marker is None:
            return
        start = marker or active[0][1]
        end = active[-1][2] if active else start
        stats = {"line_start": start, "line_end": end, "explicit_marker": marker is not None,
                 "prose_chars": 0, "math_chars": 0, "inline": 0, "display": 0, "refs": 0,
                 "first_display_line": None}
        for kind, line, _, text, display in active:
            if kind == "Equation":
                stats["math_chars"] += len("".join(text[1:-1].split()))
                stats["display" if display else "inline"] += 1
                if display and stats["first_display_line"] is None:
                    stats["first_display_line"] = line
            if kind == "Text":
                stats["prose_chars"] += len("".join(text.split()))
            if kind == "Ref":
                stats["refs"] += 1
        total = stats["prose_chars"] + stats["math_chars"]
        stats["math_source_share"] = round(stats["math_chars"]/total, 6) if total else None
        stats["status"] = "measured" if total else "empty_marker" if marker else "no_text_or_math"
        spans.append(stats)
        active.clear()
        marker = None

    for kind, a, b, display in events:
        start, end = bisect_right(starts, a), bisect_right(starts, max(a, b-1))
        text = raw[a:b].decode()
        if kind == "Heading" and first_subsection is None and re.match(r"^===\s", text):
            first_subsection = start
        if end < lo or start > hi:
            continue
        if kind in ("Parbreak", "Heading", "Marker"):
            flush()
            if kind == "Marker":
                marker = start
        elif kind != "Label":
            if start < lo or end > hi:
                raise ValueError("Range splits a Typst node. Include the whole formula or text")
            if anchor is not None and a <= anchor < b and kind in ("Text", "Equation"):
                problem = {"line": bisect_right(starts, anchor), "paragraph": len(spans)+1,
                           "source": "explicit_anchor"}
            active.append((kind, start, end, text, display))
    flush()
    if anchor is not None and problem is None:
        raise ValueError("Anchor must start inside prose or an equation")
    for span in spans:
        span["before_first_subsection"] = (
            span["line_start"] < first_subsection if first_subsection is not None else None)
    totals = {k: sum(s[k] for s in spans)
              for k in ("prose_chars", "math_chars", "inline", "display", "refs", "explicit_marker")}
    total = totals["math_chars"] + totals["prose_chars"]
    totals["math_source_share"] = round(totals["math_chars"]/total, 6) if total else None
    totals["first_display_line"] = next((s["first_display_line"] for s in spans if s["display"]), None)
    totals["measured"] = sum(s["status"] == "measured" for s in spans)
    totals["skipped"] = len(spans)-totals["measured"]
    result = {"status": "measured" if total else "no_content", "source_sha256": digest(raw),
              "lines": [lo, hi], "first_subsection": first_subsection, "totals": totals,
              "paragraphs": spans, "advisory_only": True, "call_count": 0,
              **({"problem": problem} if problem else {})}
    if writing or steps is not None or structure or relations is not None:
        from .writing import annotate
        result["writing"] = annotate(raw, events, starts, result, steps)
    if structure or relations is not None:
        from ..reader_policy import POLICY, scoped
        from .structure import build
        from .sentence_roles import describe, findings
        from .visual_cues import suggest
        result["structure"] = build(raw,events,starts,result["writing"],relations)
        result["sentence_roles"] = describe(raw,events,result["structure"],result["writing"]["bytes"])
        result["visual_cues"] = suggest(raw,events,result["structure"],result["sentence_roles"])
        role_findings = findings(result["structure"],result["sentence_roles"])
        if findings_sink is not None:
            findings_sink["findings"] = role_findings
        result["reader_advice"] = scoped({"format":"math-reader-advice-v3","policy":POLICY,
                                          "advisory_only":True,"role_rows":result["sentence_roles"]["sentences"],
                                          "findings":role_findings},
                                         [(lo,hi)])
    elif "writing" in result:
        from .writing_feedback import advice
        result["reader_advice"] = advice(raw,events,starts,result["writing"])
    return result
