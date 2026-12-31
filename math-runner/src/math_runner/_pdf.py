"""Poppler word boxes and page geometry for rendered Typst evidence."""
from math import isfinite
import xml.etree.ElementTree as ET

from ._storage import digest, read
from ._subprocess import run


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
    xml = run(["pdftotext", "-bbox", "-", "-"], data, "Cannot extract PDF boxes with pdftotext", limit=32 << 20)
    pages, layout = parse_pdf_boxes(xml)
    return ({"sha256": digest(data), "page_count": len(pages), "pages": pages,
             "source_correspondence_verified": False}, layout)


def pdf_features(path):
    return pdf_document(read(path,64 << 20))[0]
