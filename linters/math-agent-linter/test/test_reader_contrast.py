"""Paired live reader-check regression from the Sobolev authoring experiment."""
import json
import os
from pathlib import Path

import pytest

from math_agent_linter.cli import main
from math_agent_linter.engine.decision_client import load_dotenv


def test_live_reader_assigns_missing_contrast_to_second_application(tmp_path, capsys):
    load_dotenv()
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        pytest.skip("Gemini API key required for live reader-check")

    fixture = Path(__file__).parent / "reader_check_fixtures" / "isometry_two_roles.typ"
    explained = fixture.read_text(encoding="utf-8")
    contrast = (
        "Whereas the isometry first transferred the Cauchy property from $H^s$ to $L^2$, "
        "we now use the same norm identity to recover convergence in $H^s$ from convergence in $L^2$:"
    )
    assert explained.count(contrast) == 1
    source = tmp_path / "source.typ"
    for replacement in (contrast, "Apply the identity again:", "A further application gives the equality below:"):
        has_contrast = replacement == contrast
        source.write_text(explained.replace(contrast, replacement), encoding="utf-8")
        status = main([
            "reader-check", str(source), "--subsection", "S01", "--all-proof-paragraphs",
            "--repo-root", str(tmp_path), "--cache-dir", str(tmp_path / "cache"), "--json",
        ])
        report = json.loads(capsys.readouterr().out)
        first, second = report["reader_paragraphs"]
        assert first["passed"]
        assert (second["checks"]["repeated_tool_contrast"] >= second["check_floor"]) == has_contrast
        assert report["passed"] == has_contrast
        assert status == (0 if has_contrast else 1)
