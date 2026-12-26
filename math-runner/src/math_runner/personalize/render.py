"""Local previews. Only an authorized run may request the live document gate."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from .._book_render import HEADER, STANDALONE_ENTRY
from .._pdf import parse_pdf_boxes
from .._storage import digest, read, require
from .._subprocess import run as run_bounded
from . import storage

THEMES = ("light", "dark")
LIMIT = 40 << 20
def require_standalone_heading(config, raw):
    """Check eligibility with the same linter that will produce the excerpt."""
    with TemporaryDirectory(prefix="math-excerpt-heading-") as tmp:
        path = Path(tmp) / "chapter.typ"
        storage.write(path, raw)
        status = _command([config.math_agent_linter_bin, "excerpt-heading", str(path)],
                          path.parent, config.default_gate_timeout_sec)
    require(status == "compiled", "Cannot verify a standalone `=` or `==` heading with the excerpt renderer")


def _command(argv, cwd, timeout, *, capture_json=False):
    try:
        result = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return ("timeout", None) if capture_json else "timeout"
    except OSError:
        return ("unavailable", None) if capture_json else "unavailable"
    if result.returncode:
        return ("compile_failed", None) if capture_json else "compile_failed"
    if result.stderr.strip():
        return ("diagnostic", None) if capture_json else "diagnostic"
    if not capture_json:
        return "compiled"
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "diagnostic", None
    if not isinstance(payload, dict):
        return "diagnostic", None
    return "compiled", payload


def inspect_pdf(pdf):
    """Compare visible pages and words from the same PDF bytes in every pass."""
    def capture(limit, *args):
        return run_bounded(
            args,
            pdf,
            "Invalid PDF inspection output",
            timeout=60,
            limit=limit,
            stderr=subprocess.DEVNULL,
            require_nonempty=True,
        )
    try:
        require(isinstance(pdf, bytes) and len(pdf) <= LIMIT and pdf.startswith(b"%PDF-"), "Invalid PDF input")
        pages, layout = parse_pdf_boxes(capture(32 << 20, "pdftotext", "-bbox", "-", "-"))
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
    except (OSError, ValueError, KeyError) as exc:
        raise ValueError("Cannot inspect PDF pages with pdftotext and pdftoppm") from exc


def visible_pair(pair):
    light, dark = pair["light"], pair["dark"]
    return (light["pages"] == dark["pages"] and light["text_sha256"] == dark["text_sha256"]
            and light["raster_sha256"] != dark["raster_sha256"]
            and light["out_of_page_words"] == dark["out_of_page_words"] == 0)


def compile_pair(config, binding, raw, project, parent, *, sheet=False):
    """A book uses the linter's source fork. A standalone manuscript uses the same excerpt path."""
    reports, outputs = {}, {}
    with TemporaryDirectory(dir=parent, prefix=".preview-") as d:
        folder = Path(d).resolve()
        source = folder / ("preview.typ" if sheet or project else "chapter.typ")
        paths = {theme: folder / (theme + ".pdf") for theme in THEMES}
        if sheet:
            storage.write(source, HEADER + raw)
        else:
            root, mount = folder, []
            if project:
                root = Path(binding["repo"])
                relative = Path(binding["target"]).relative_to(root)
                require((root / "main.typ").is_file() and relative != Path("main.typ"),
                        "--project-render needs a section in a Typst book with main.typ")
                mount = ["--replace-in-repo", str(relative)]
            else:
                storage.write(folder / "main.typ", STANDALONE_ENTRY)
            storage.write(source, raw)
            status, payload = _command([config.math_agent_linter_bin, "render-excerpt", str(source),
                               "--repo-root", str(root), *mount,
                               "--output-pdf", str(paths["light"]), "--output-dark-pdf", str(paths["dark"]),
                               "--theme", "both", "--compile-mode", "book", "--verify-input",
                               "--verify-single-include", "--json"],
                              root, config.default_gate_timeout_sec, capture_json=True)
            compiled_deps = (payload or {}).get("compiled_inputs") if isinstance(payload, dict) else None
            if status == "compiled" and project:
                if (
                    not isinstance(compiled_deps, dict)
                    or "main.typ" not in compiled_deps
                    or not all(isinstance(k, str) and isinstance(v, str) for k, v in compiled_deps.items())
                ):
                    status = "missing_dependencies"
        for theme, dest in paths.items():
            if sheet:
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
                        if not sheet and project:
                            result["dependencies"] = dict(sorted(compiled_deps.items()))
                        outputs[theme] = pdf
                else:
                    result["status"] = "missing_pdf"
            reports[theme] = result
    return reports, outputs


def distinct(reports):
    return (set(reports) == set(THEMES) and all(r["status"] == "compiled" and r["sha256"]
            for r in reports.values()) and reports["light"]["sha256"] != reports["dark"]["sha256"]
            and visible_pair({k: v["visual"] for k, v in reports.items()}))
