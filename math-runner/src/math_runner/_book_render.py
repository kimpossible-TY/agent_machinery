"""Shared Typst entry point for standalone two-theme book rendering."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from ._publish import write

HEADER = b"""#set page(fill: if sys.inputs.at("theme", default: "light") == "dark" {rgb("#14212e")} else {white})
#set text(fill: if sys.inputs.at("theme", default: "light") == "dark" {rgb("#f2f6ff")} else {rgb("#172535")})
"""
STANDALONE_ENTRY = HEADER + b'#include "chapter.typ"\n'


@contextmanager
def standalone_book():
    with TemporaryDirectory(prefix="math-personalized-book-") as tmp:
        root = Path(tmp).resolve()
        write(root / "main.typ", STANDALONE_ENTRY)
        yield root, "chapter.typ"
