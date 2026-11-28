"""Unit tests for Phase 1 parallelism in `math-agent-linter` (`DecisionClient` batches & Light/Dark rendering)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Mapping

import pytest

from math_agent_linter.engine import renderer
from math_agent_linter.engine.cache import DecisionCache
from math_agent_linter.engine.decision_client import (
    ENV_BATCH_CONCURRENCY,
    DecisionClient,
    MockDecisionsResource,
)
from math_agent_linter.models import BlockSpan, ParsedDocument, QuestionSpec


def _make_dummy_doc_and_questions(n: int = 9) -> tuple[ParsedDocument, list[QuestionSpec]]:
    blocks = [
        BlockSpan(
            block_id=f"P{i:02d}",
            kind="P",
            subsection_id="S01",
            line_start=i * 2 + 1,
            line_end=i * 2 + 2,
            text=f"Paragraph {i} mathematical exposition.",
        )
        for i in range(1, n + 1)
    ]
    doc = ParsedDocument(
        target_path="dummy.typ",
        mode="section-check",
        raw_text="\n".join(b.text for b in blocks),
        tagged_text="\n".join(f"[{b.block_id}] {b.text}" for b in blocks),
        blocks=blocks,
        references=[],
        glossary_summary="",
    )
    questions = [
        QuestionSpec(
            key=f"P{i:02d}__P_missing_justification",
            block_id=f"P{i:02d}",
            template_id="P_missing_justification",
            qtype="noul",
            instructions=f"Check [P{i:02d}].",
            criteria={"yes": "Defect present.", "no": "No defect."},
            group="P",
            direction="defect",
        )
        for i in range(1, n + 1)
    ]
    return doc, questions


class _DelayedTrackingDecisionsResource:
    """Thread-safe fake Decisions resource measuring peak concurrency across batch calls."""

    def __init__(self, delay_sec: float = 0.25) -> None:
        self._delay_sec = delay_sec
        self._inner = MockDecisionsResource()
        self._lock = threading.Lock()
        self.active = 0
        self.peak_active = 0
        self.call_count = 0
        self.first_start: float | None = None
        self.last_end: float | None = None

    def create(
        self,
        *,
        model: str,
        input: Any,
        questions: Mapping[str, Mapping[str, Any]],
    ) -> Any:
        now_s = time.monotonic()
        with self._lock:
            self.active += 1
            self.call_count += 1
            if self.first_start is None or now_s < self.first_start:
                self.first_start = now_s
            if self.active > self.peak_active:
                self.peak_active = self.active
        try:
            time.sleep(self._delay_sec)
            return self._inner.create(model=model, input=input, questions=questions)
        finally:
            now_e = time.monotonic()
            with self._lock:
                if self.last_end is None or now_e > self.last_end:
                    self.last_end = now_e
                self.active -= 1


def test_decision_client_evaluates_batches_concurrently_and_caches_deterministically(
    tmp_path: Path,
) -> None:
    doc, questions = _make_dummy_doc_and_questions(9)
    fake_res = _DelayedTrackingDecisionsResource(delay_sec=0.25)
    cache = DecisionCache(tmp_path / "cache.sqlite3")
    try:
        client = DecisionClient(
            client=fake_res,
            max_per_request=3,  # 9 questions -> 3 batches of 3
            max_batch_concurrency=3,
            cache=cache,
        )
        answers = client.evaluate(doc, questions)

        assert fake_res.call_count == 3
        assert fake_res.peak_active >= 2, f"Expected concurrent batches, got peak_active={fake_res.peak_active}"
        assert fake_res.first_start is not None and fake_res.last_end is not None
        api_span = fake_res.last_end - fake_res.first_start
        assert api_span < 0.60, f"Expected parallel API span (<0.60s vs 0.75s serial), took {api_span:.3f}s"
        assert list(answers.keys()) == [q.key for q in questions]
        assert cache.count() == 9

        # Warm second pass hits 100% cache with 0 API calls
        answers2 = client.evaluate(doc, questions)
        assert fake_res.call_count == 3
        assert client.last_cache_stats == {"hits": 9, "misses": 0, "total": 9}
        assert list(answers2.keys()) == [q.key for q in questions]
    finally:
        cache.close()


def test_decision_client_respects_sequential_concurrency_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc, questions = _make_dummy_doc_and_questions(6)
    fake_res = _DelayedTrackingDecisionsResource(delay_sec=0.05)
    monkeypatch.setenv(ENV_BATCH_CONCURRENCY, "1")
    client = DecisionClient(
        client=fake_res,
        max_per_request=2,  # 3 batches
        no_cache=True,
    )
    assert client.max_batch_concurrency == 1
    answers = client.evaluate(doc, questions)
    assert fake_res.call_count == 3
    assert fake_res.peak_active == 1
    assert list(answers.keys()) == [q.key for q in questions]


def test_render_section_excerpt_runs_light_dark_compile_and_rasterize_concurrently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "book"
    repo.mkdir()
    (repo / "main.typ").write_text(
        '#include "s1.typ"\n',
        encoding="utf-8",
    )
    target = repo / "s1.typ"
    target.write_text("== Sample Section\n\nBody text.\n", encoding="utf-8")

    lock = threading.Lock()
    compile_active = 0
    compile_peak = 0
    raster_active = 0
    raster_peak = 0

    def fake_compile(
        target_path: str | Path,
        output_pdf: str | Path,
        **kwargs: Any,
    ) -> Path:
        nonlocal compile_active, compile_peak
        with lock:
            compile_active += 1
            compile_peak = max(compile_peak, compile_active)
        try:
            time.sleep(0.20)
            out = Path(output_pdf)
            out.parent.mkdir(parents=True, exist_ok=True)
            tag = (kwargs.get("sys_inputs") or {}).get("theme", "light")
            out.write_bytes(f"%PDF-1.4 {tag}".encode("ascii"))
            return out
        finally:
            with lock:
                compile_active -= 1

    def fake_find_range(*args: Any, **kwargs: Any) -> tuple[int, int, int]:
        return (1, 2, 2)

    def fake_slice(
        input_pdf: str | Path,
        output_pdf: str | Path,
        start_page: int,
        end_page: int,
        **kwargs: Any,
    ) -> Path:
        out = Path(output_pdf)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(Path(input_pdf).read_bytes())
        return out

    def fake_pdftoppm(
        pdf_path: str | Path,
        output_dir: str | Path,
        *,
        dpi: int = 150,
        prefix: str = "page",
        **kwargs: Any,
    ) -> list[Path]:
        nonlocal raster_active, raster_peak
        with lock:
            raster_active += 1
            raster_peak = max(raster_peak, raster_active)
        try:
            time.sleep(0.20)
            out_dir = Path(output_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            p1 = out_dir / f"{prefix}-1.png"
            p1.write_bytes(f"PNG-{prefix}".encode("ascii"))
            return [p1]
        finally:
            with lock:
                raster_active -= 1

    def fake_page_texts(pdf_path: str | Path, **kwargs: Any) -> list[str]:
        nonlocal raster_active, raster_peak
        with lock:
            raster_active += 1
            raster_peak = max(raster_peak, raster_active)
        try:
            time.sleep(0.15)
            return ["Sample Section page 1"]
        finally:
            with lock:
                raster_active -= 1

    monkeypatch.setattr(renderer, "compile_typst_to_pdf", fake_compile)
    monkeypatch.setattr(renderer, "find_section_page_range", fake_find_range)
    monkeypatch.setattr(renderer, "slice_pdf_pages", fake_slice)
    monkeypatch.setattr(renderer, "pdf_to_png_pages", fake_pdftoppm)
    monkeypatch.setattr(renderer, "extract_pdf_page_texts", fake_page_texts)

    out_light = tmp_path / "out" / "excerpt.pdf"
    t0 = time.monotonic()
    with renderer.render_section_excerpt(
        target,
        repo,
        output_pdf=out_light,
        theme="both",
        compile_mode="book",
        include_page_images=True,
    ) as art:
        elapsed = time.monotonic() - t0
        assert compile_peak == 2, f"Expected Light+Dark concurrent compile, got peak={compile_peak}"
        assert raster_peak >= 2, f"Expected concurrent pdftotext/pdftoppm, got peak={raster_peak}"
        # Serial would be 0.20*2 + 0.20*2 + 0.15 = 0.95s; parallel should be ~0.45s
        assert elapsed < 0.78, f"Expected parallel render speedup (<0.78s), took {elapsed:.3f}s"
        assert art.pdf_path == out_light.resolve()
        assert art.dark_pdf_path == out_light.with_name("excerpt_dark.pdf").resolve()
        assert len(art.page_images_base64) == 1
        assert len(art.dark_page_images_base64) == 1
        assert art.page_texts == ["Sample Section page 1"]
