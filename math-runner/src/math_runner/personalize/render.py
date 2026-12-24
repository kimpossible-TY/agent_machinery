"""Local previews. Only an authorized run may request the live document gate."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from ..study import measure
from ..study.corpus.verify import require
from ..study.files import digest, read
from . import storage

THEMES = ("light", "dark")
LIMIT = 40 << 20
HEADER = b"""#set page(fill: if sys.inputs.at("theme", default: "light") == "dark" {rgb("#14212e")} else {white})
#set text(fill: if sys.inputs.at("theme", default: "light") == "dark" {rgb("#f2f6ff")} else {rgb("#172535")})
"""
STANDALONE_ENTRY = HEADER + b'#include "chapter.typ"\n'
HEADING_LINE = re.compile(r"^\s*(={1,2})\s+(.+?)\s*$")


def _clean_heading(raw):
    text = re.sub(r"//.*$", "", raw).strip()
    text = re.sub(r"\s*<[A-Za-z0-9_.:-]+>\s*$", "", text).strip()
    text = re.sub(r"\s*#\(s\.tag\)\([^)]*\)\s*$", "", text).strip()
    text = text.replace("*", "").replace("_", "")
    return re.sub(r"\s+", " ", text).strip()


def _has_standalone_heading(raw):
    for line in raw.decode().splitlines():
        match = HEADING_LINE.match(line)
        if match and _clean_heading(match.group(2)):
            return True
    return False


def require_standalone_heading(raw):
    """Match the excerpt renderer's `=`/`==` heading condition before approval."""
    if not _has_standalone_heading(raw):
        raise ValueError("Standalone material needs a `=` or `==` heading with a title")


@contextmanager
def standalone_book():
    """Use the ordinary two-theme document renderer on the unmodified input."""
    with TemporaryDirectory(prefix="math-personalized-book-") as tmp:
        root = Path(tmp).resolve()
        storage.write(root / "main.typ", STANDALONE_ENTRY)
        yield root, "chapter.typ"


def _command(argv, cwd, timeout):
    try:
        result = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "unavailable"
    if result.returncode:
        return "compile_failed"
    if result.stderr.strip():
        return "diagnostic"
    return "compiled"


def inspect_pdf(pdf):
    """Compare visible pages and words from the same PDF bytes in every pass."""
    def capture(limit, *args):
        proc = subprocess.run(args, input=pdf, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
        require(proc.returncode == 0 and 0 < len(proc.stdout) <= limit, "Invalid PDF inspection output")
        return proc.stdout
    try:
        require(isinstance(pdf, bytes) and len(pdf) <= LIMIT and pdf.startswith(b"%PDF-"), "Invalid PDF input")
        pages, layout = measure.parse_pdf_boxes(capture(32 << 20, "pdftotext", "-bbox", "-", "-"))
        text = ["".join(word for _, word in page) for page in layout]
        require(any(text), "No visible text to verify")
        # RGB pixels keep color-only changes visible in the comparison digest.
        hashes = []
        for first in range(1, len(pages) + 1, 12):
            last = min(len(pages), first + 11)
            limit = (last - first + 1) * (480 * 480 * 3 + 128)
            raster = capture(limit, "pdftoppm", "-scale-to", "480", "-f", str(first), "-l", str(last), "-")
            require(raster.startswith(b"P6"), "Unreadable raster")
            hashes.append(digest(raster))
        return {"pages": len(pages), "text_sha256": digest(text),
                "raster_sha256": digest(hashes),
                "extracted_characters": sum(len("".join(t.split())) for t in text),
                "out_of_page_words": sum(page["outside_page"] for page in pages)}
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Cannot inspect PDF pages with pdftotext and pdftoppm") from exc


def visible_pair(pair):
    light, dark = pair["light"], pair["dark"]
    return (light["pages"] == dark["pages"] and light["text_sha256"] == dark["text_sha256"]
            and light["raster_sha256"] != dark["raster_sha256"]
            and light["out_of_page_words"] == dark["out_of_page_words"] == 0)


def compile_pair(config, binding, raw, project, parent):
    """A book uses the linter's source fork. A standalone manuscript uses the same excerpt path."""
    reports, outputs = {}, {}
    with TemporaryDirectory(dir=parent, prefix=".preview-") as d:
        folder = Path(d).resolve()
        excerpt = project or _has_standalone_heading(raw)
        source = folder / ("chapter.typ" if not project and excerpt else "preview.typ")
        paths = {t: folder / (t + ".pdf") for t in THEMES}
        if project:
            root = Path(binding["repo"])
            rel = Path(binding["target"]).relative_to(root)
            require((root / "main.typ").is_file() and rel != Path("main.typ"),
                    "--project-render needs a section in a Typst book with main.typ")
            storage.write(source, raw)
            status = _command([config.math_agent_linter_bin, "render-excerpt", str(source),
                               "--repo-root", str(root), "--replace-in-repo", str(rel),
                               "--output-pdf", str(paths["light"]), "--output-dark-pdf", str(paths["dark"]),
                               "--theme", "both", "--compile-mode", "book", "--verify-input", "--json"], root,
                              config.default_gate_timeout_sec)
        elif excerpt:
            storage.write(folder / "main.typ", STANDALONE_ENTRY)
            storage.write(source, raw)
            status = _command([config.math_agent_linter_bin, "render-excerpt", str(source),
                               "--repo-root", str(folder),
                               "--output-pdf", str(paths["light"]), "--output-dark-pdf", str(paths["dark"]),
                               "--theme", "both", "--compile-mode", "book", "--verify-input", "--json"],
                              folder, config.default_gate_timeout_sec)
        else:
            # A headingless standalone document (such as the explanation sheet)
            # has no project dependencies or package imports.
            storage.write(source, HEADER + raw)
        for theme, dest in paths.items():
            if not excerpt:
                status = _command(["typst", "compile", "--creation-timestamp", "1735689600",
                                   "--root", str(folder), "--input", "theme=" + theme,
                                   "--diagnostic-format", "short", str(source), str(dest)], folder, 45)
            result = {"status": status, "sha256": None}
            if status == "compiled":
                pdf = read(dest, LIMIT) if dest.is_file() else b""
                if pdf.startswith(b"%PDF-"):
                    try:
                        result["visual"] = inspect_pdf(pdf)
                    except ValueError:
                        result["status"] = "visual_unverified"
                    else:
                        result["sha256"] = digest(pdf)
                        outputs[theme] = pdf
                else:
                    result["status"] = "missing_pdf"
            reports[theme] = result
    return reports, outputs


def distinct(reports):
    return (set(reports) == set(THEMES) and all(r["status"] == "compiled" and r["sha256"]
            for r in reports.values()) and reports["light"]["sha256"] != reports["dark"]["sha256"]
            and visible_pair({k: v["visual"] for k, v in reports.items()}))
