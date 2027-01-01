"""Gemini Decisions API (`gemini-decision-2`) client wrapper and offline mock."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from math_agent_linter.catalog import (
    DEFAULT_BATCH_SIZE,
    TEMPLATES_BY_ID,
    chunk_questions,
    to_api_questions,
)
from math_agent_linter.engine.cache import (
    DEFAULT_DECISION_MODEL,
    DecisionCache,
    compute_document_cache_keys,
    review_packet_keys,
    resolve_decision_cache,
)
from math_agent_linter.models import DecisionAnswer, ParsedDocument, QuestionSpec

DECISIONS_API_VERSION = "v1beta"
DEFAULT_MAX_BATCH_CONCURRENCY = 3
ENV_BATCH_CONCURRENCY = "MATH_AGENT_LINTER_BATCH_CONCURRENCY"


def _resolve_batch_concurrency(explicit: int | None) -> int:
    if explicit is not None:
        return max(1, int(explicit))
    raw = os.environ.get(ENV_BATCH_CONCURRENCY, "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return DEFAULT_MAX_BATCH_CONCURRENCY


def load_dotenv(env_path: str | Path | None = None) -> list[str]:
    """Load `KEY=VALUE` pairs from a `.env` file into `os.environ` without overwriting.

    Searches `env_path` when provided, otherwise checks `Path.cwd() / ".env"` and
    walks upward from this package's source tree to find the repository `.env`.
    Returns the list of environment variable *names* populated (never values).
    """
    candidates: list[Path] = []
    if env_path is not None:
        candidates.append(Path(env_path))
    else:
        candidates.append(Path.cwd() / ".env")
        for parent in Path(__file__).resolve().parents:
            cand = parent / ".env"
            if cand not in candidates:
                candidates.append(cand)
            if (parent / "pyproject.toml").is_file():
                break

    target: Path | None = next((p for p in candidates if p.is_file()), None)
    if target is None:
        return []

    loaded_keys: list[str] = []
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key not in os.environ:
            os.environ[key] = value
            loaded_keys.append(key)
    return loaded_keys


class DecisionsResourceProtocol(Protocol):
    """Minimal protocol satisfied by `genai.Client(...).decisions` and fakes."""

    def create(
        self,
        *,
        model: str,
        input: Any,
        questions: Mapping[str, Mapping[str, Any]],
    ) -> Any: ...


class GenAIClientProtocol(Protocol):
    """Minimal protocol satisfied by `google.genai.Client` and fake clients."""

    @property
    def decisions(self) -> DecisionsResourceProtocol: ...


VALID_DECISION_CONTENT_TYPES: frozenset[str] = frozenset(
    {"text", "image", "document", "audio", "video"}
)


def build_decision_input(
    doc: ParsedDocument,
    *,
    media_blocks: Sequence[Mapping[str, Any]] | None = None,
    glossary_text: str | None = None,
    page_index_text: str | None = None,
) -> str | list[dict[str, Any]]:
    """Construct the shared `input` prefix sent to `client.decisions.create`.

    Combines prior glossary summary (when present), the block-tagged Typst source,
    any resolved `[Target_R_i]` reference excerpts not already present in
    ``doc.tagged_text``, and an optional `[Rendered Page Index]`. When
    ``media_blocks`` are supplied (multimodal ``document-check``), returns a list
    of typed content blocks starting with ``text`` followed by interleaved
    ``text`` labels and ``image`` / ``document`` blocks matching `google-genai`
    `DecisionInputContent`.
    """
    sections: list[str] = []

    effective_glossary = (
        glossary_text.strip()
        if glossary_text is not None
        else doc.glossary_summary.strip()
    )
    if effective_glossary and effective_glossary not in doc.tagged_text:
        sections.append(
            "=== ESTABLISHED GLOSSARY & SYMBOLS ===\n" + effective_glossary
        )

    effective_lexicon = (getattr(doc, "lexicon_summary", "") or "").strip()
    if effective_lexicon and effective_lexicon not in doc.tagged_text:
        sections.append(
            "=== PROJECT TERMINOLOGY & REGISTER ===\n" + effective_lexicon
        )

    sections.append(
        f"=== TAGGED TYPST DOCUMENT ({doc.target_path}, mode={doc.mode}) ===\n"
        + doc.tagged_text
    )

    missing_targets: list[str] = []
    for ref in doc.references:
        target_tag = f"[Target_{ref.block_id}]"
        if target_tag in doc.tagged_text:
            continue
        excerpt = ref.target_excerpt if ref.target_excerpt is not None else "<UNRESOLVED TARGET>"
        missing_targets.append(
            f"{target_tag} (syntax={ref.ref_syntax}, key={ref.target_key}):\n{excerpt}"
        )

    if missing_targets:
        sections.append(
            "=== RESOLVED REFERENCE TARGETS ===\n" + "\n\n".join(missing_targets)
        )

    cleaned_index = (page_index_text or "").strip()
    index_already_in_media = bool(
        cleaned_index
        and media_blocks
        and any(
            isinstance(b, Mapping)
            and b.get("type") == "text"
            and "[Rendered Page Index]" in str(b.get("text", ""))
            for b in media_blocks
        )
    )

    if not media_blocks:
        if cleaned_index and "[Rendered Page Index]" not in "\n\n".join(sections):
            sections.append(cleaned_index)
        return "\n\n".join(sections)

    combined_text = "\n\n".join(sections)
    content_blocks: list[dict[str, Any]] = [{"type": "text", "text": combined_text}]
    if (
        cleaned_index
        and not index_already_in_media
        and "[Rendered Page Index]" not in combined_text
    ):
        content_blocks.append({"type": "text", "text": cleaned_index})

    for block in media_blocks:
        part = dict(block)
        part_type = part.get("type")
        if part_type not in VALID_DECISION_CONTENT_TYPES:
            raise ValueError(
                f"Unsupported Decisions API content block type {part_type!r}; "
                f"expected one of {sorted(VALID_DECISION_CONTENT_TYPES)}."
            )
        content_blocks.append(part)
    return content_blocks


def _parse_single_answer(key: str, spec: QuestionSpec, raw: Any) -> DecisionAnswer:
    """Normalize a Decisions API SDK answer object or mock dict into `DecisionAnswer`."""
    if isinstance(raw, DecisionAnswer):
        return raw

    def _get(name: str, default: Any = None) -> Any:
        if isinstance(raw, Mapping):
            return raw.get(name, default)
        return getattr(raw, name, default)

    qtype = _get("type") or _get("qtype") or spec.qtype
    confidence_val = _get("confidence", 1.0)
    confidence = float(confidence_val) if confidence_val is not None else 1.0

    probs_raw = _get("probabilities") or {}
    probabilities = {str(k): float(v) for k, v in dict(probs_raw).items()}

    if qtype == "noul":
        noul_val = _get("noul")
        return DecisionAnswer(
            key=key,
            qtype="noul",
            noul=float(noul_val) if noul_val is not None else 0.5,
            probabilities=probabilities,
            confidence=confidence,
        )
    if qtype == "choice":
        choice_val = _get("choice")
        if choice_val is None and probabilities:
            choice_val = max(probabilities, key=probabilities.__getitem__)
        return DecisionAnswer(
            key=key,
            qtype="choice",
            choice=str(choice_val) if choice_val is not None else None,
            probabilities=probabilities,
            confidence=confidence,
        )
    if qtype == "score":
        score_val = _get("score")
        return DecisionAnswer(
            key=key,
            qtype="score",
            score=float(score_val) if score_val is not None else 1.0,
            probabilities=probabilities,
            confidence=confidence,
        )
    raise ValueError(f"Unexpected answer type {qtype!r} for question key {key!r}")


class DecisionClient:
    """High-level wrapper around `google-genai` Decisions API (`v1beta`)."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        api_key: str | None = None,
        model: str = DEFAULT_DECISION_MODEL,
        max_per_request: int = DEFAULT_BATCH_SIZE,
        max_batch_concurrency: int | None = None,
        cache: DecisionCache | None = None,
        rendered: Any | None = None,
        no_cache: bool = False,
    ) -> None:
        self._client = client
        self._injected_client = client is not None
        self._api_key = api_key
        self.model = model
        self.max_per_request = max_per_request
        self.max_batch_concurrency = _resolve_batch_concurrency(max_batch_concurrency)
        self._cache = cache
        self._rendered = rendered
        self._no_cache = no_cache
        self.last_request_attempted = False
        self.last_cache_stats: dict[str, int] = {
            "hits": 0,
            "misses": 0,
            "total": 0,
        }

    def _resolve_active_cache(
        self,
        *,
        cache: DecisionCache | None = None,
        no_cache: bool | None = None,
    ) -> DecisionCache | None:
        effective_no_cache = self._no_cache if no_cache is None else no_cache
        if effective_no_cache:
            return None
        explicit_cache = cache if cache is not None else self._cache
        if explicit_cache is not None:
            return resolve_decision_cache(cache=explicit_cache, no_cache=False)
        # Keep injected offline mocks isolated unless an explicit DecisionCache is supplied;
        # enable default SQLite WAL cache automatically for live API evaluations.
        if self._injected_client:
            return None
        return resolve_decision_cache(no_cache=False)

    def _get_decisions_resource(self) -> DecisionsResourceProtocol:
        if self._client is None:
            load_dotenv()
            from google import genai

            kwargs: dict[str, Any] = {
                "http_options": {"api_version": DECISIONS_API_VERSION}
            }
            if self._api_key is not None:
                kwargs["api_key"] = self._api_key
            self._client = genai.Client(**kwargs)

        if hasattr(self._client, "decisions"):
            return self._client.decisions
        if hasattr(self._client, "create"):
            return self._client
        raise TypeError(
            "Injected client must expose `.decisions.create(...)` or `.create(...)`."
        )

    def build_request_payloads(
        self,
        doc: ParsedDocument,
        questions: Sequence[QuestionSpec],
        *,
        media_blocks: Sequence[Mapping[str, Any]] | None = None,
        glossary_text: str | None = None,
        page_index_text: str | None = None,
    ) -> list[dict[str, Any]]:
        """Build the exact sequence of `decisions.create` request dicts (for dry-run/tests)."""
        batches = chunk_questions(list(questions), max_per_request=self.max_per_request)
        if not batches:
            return []
        shared_input = build_decision_input(
            doc,
            media_blocks=media_blocks,
            glossary_text=glossary_text,
            page_index_text=page_index_text,
        )
        return [
            {
                "model": self.model,
                "input": shared_input,
                "questions": to_api_questions(batch),
            }
            for batch in batches
        ]

    def evaluate(
        self,
        doc: ParsedDocument,
        questions: Sequence[QuestionSpec],
        *,
        media_blocks: Sequence[Mapping[str, Any]] | None = None,
        glossary_text: str | None = None,
        page_index_text: str | None = None,
        rendered: Any | None = None,
        cache: DecisionCache | None = None,
        no_cache: bool | None = None,
    ) -> dict[str, DecisionAnswer]:
        """Evaluate all QuestionSpecs with content-addressed incremental caching and batching."""
        self.last_request_attempted = False
        question_list = list(questions)
        if not question_list:
            self.last_cache_stats = {"hits": 0, "misses": 0, "total": 0}
            return {}

        active_cache = self._resolve_active_cache(cache=cache, no_cache=no_cache)
        try:
            return self._evaluate_questions(
                doc, question_list, active_cache, media_blocks, glossary_text, page_index_text, rendered
            )
        finally:
            if active_cache is not None and cache is None and self._cache is None:
                active_cache.close()

    def _evaluate_questions(
        self,
        doc: ParsedDocument,
        question_list: list[QuestionSpec],
        active_cache: DecisionCache | None,
        media_blocks: Sequence[Mapping[str, Any]] | None,
        glossary_text: str | None,
        page_index_text: str | None,
        rendered: Any | None,
    ) -> dict[str, DecisionAnswer]:
        effective_rendered = rendered if rendered is not None else self._rendered

        cache_keys: dict[str, str] = {}
        cached_answers: dict[str, DecisionAnswer] = {}
        if active_cache is not None:
            if doc.mode == "math-review":
                packets = self.build_request_payloads(
                    doc, question_list, media_blocks=media_blocks, glossary_text=glossary_text,
                    page_index_text=page_index_text,
                )
                for packet in packets:
                    cache_keys.update(review_packet_keys(packet))
            else:
                cache_keys = compute_document_cache_keys(
                    doc,
                    question_list,
                    model=self.model,
                    glossary_text=glossary_text,
                    rendered=effective_rendered,
                    media_blocks=media_blocks,
                )
            cached_answers = active_cache.get_many(cache_keys)
            if doc.mode == "math-review" and len(cached_answers) != len(question_list):
                # Re-batching only missing questions would change the reviewed context.
                cached_answers = {}

        missing_questions = [
            spec for spec in question_list if spec.key not in cached_answers
        ]
        self.last_cache_stats = {
            "hits": len(cached_answers),
            "misses": len(missing_questions),
            "total": len(question_list),
        }

        if not missing_questions:
            return {spec.key: cached_answers[spec.key] for spec in question_list}

        batches = chunk_questions(
            missing_questions, max_per_request=self.max_per_request
        )
        shared_input = build_decision_input(
            doc,
            media_blocks=media_blocks,
            glossary_text=glossary_text,
            page_index_text=page_index_text,
        )
        decisions_resource = self._get_decisions_resource()

        def _eval_batch(batch: Sequence[QuestionSpec]) -> dict[str, DecisionAnswer]:
            api_questions = to_api_questions(batch)
            self.last_request_attempted = True
            response = decisions_resource.create(
                model=self.model,
                input=shared_input,
                questions=api_questions,
            )
            raw_answers = (
                response.get("answers", {})
                if isinstance(response, Mapping)
                else getattr(response, "answers", None) or {}
            )
            batch_out: dict[str, DecisionAnswer] = {}
            for spec in batch:
                if spec.key not in raw_answers:
                    raise KeyError(
                        f"Decisions API response omitted expected question key {spec.key!r}"
                    )
                batch_out[spec.key] = _parse_single_answer(
                    spec.key, spec, raw_answers[spec.key]
                )
            return batch_out

        fresh_answers: dict[str, DecisionAnswer] = {}
        worker_count = min(self.max_batch_concurrency, len(batches))
        if worker_count <= 1:
            for batch in batches:
                fresh_answers.update(_eval_batch(batch))
        else:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = [pool.submit(_eval_batch, batch) for batch in batches]
                for fut in futures:
                    fresh_answers.update(fut.result())

        if active_cache is not None and fresh_answers:
            active_cache.put_many(
                [
                    (
                        cache_keys[spec.key],
                        spec.template_id,
                        self.model,
                        fresh_answers[spec.key],
                    )
                    for spec in missing_questions
                ]
            )

        merged = cached_answers | fresh_answers
        return {spec.key: merged[spec.key] for spec in question_list}


def evaluate_document_questions(
    doc: ParsedDocument,
    questions: Sequence[QuestionSpec],
    *,
    decision_client: DecisionClient | None = None,
    media_blocks: Sequence[Mapping[str, Any]] | None = None,
    glossary_text: str | None = None,
    page_index_text: str | None = None,
    rendered: Any | None = None,
    cache: DecisionCache | None = None,
    no_cache: bool = False,
) -> tuple[dict[str, DecisionAnswer], dict[str, int]]:
    """Evaluate document questions and return `(answers_in_order, cache_stats)`."""
    client = decision_client or DecisionClient(
        cache=cache, rendered=rendered, no_cache=no_cache
    )
    answers = client.evaluate(
        doc,
        questions,
        media_blocks=media_blocks,
        glossary_text=glossary_text,
        page_index_text=page_index_text,
        rendered=rendered,
        cache=cache,
        no_cache=no_cache,
    )
    return answers, dict(client.last_cache_stats)


@dataclass
class _MockDecisionResponse:
    """Lightweight response container mirroring `CreateDecisionResponse.answers`."""

    answers: dict[str, dict[str, Any]]


@dataclass
class MockDecisionsResource:
    """Deterministic offline Decisions API mock for unit tests and `--dry-run`.

    Supports exact-key or template-ID answer overrides and records every call
    received in ``calls``.
    """

    overrides: dict[str, DecisionAnswer | dict[str, Any]] = field(default_factory=dict)
    default_confidence: float = 0.95
    calls: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def create(
        self,
        *,
        model: str,
        input: Any,
        questions: Mapping[str, Mapping[str, Any]],
    ) -> _MockDecisionResponse:
        with self._lock:
            self.calls.append(
                {
                    "model": model,
                    "input": input,
                    "questions": dict(questions),
                }
            )
        answers: dict[str, dict[str, Any]] = {}
        for key, q_payload in questions.items():
            template_id = key.split("__", 1)[1] if "__" in key else key
            override = self.overrides.get(key) or self.overrides.get(template_id)
            if override is not None:
                if isinstance(override, DecisionAnswer):
                    answers[key] = {
                        "type": override.qtype,
                        "noul": override.noul,
                        "choice": override.choice,
                        "score": override.score,
                        "probabilities": dict(override.probabilities),
                        "confidence": override.confidence,
                    }
                else:
                    answers[key] = dict(override)
                continue

            qtype = q_payload["type"]
            tpl = TEMPLATES_BY_ID.get(template_id)
            if qtype == "noul":
                is_defect = tpl is not None and tpl.direction == "defect"
                answers[key] = {
                    "type": "noul",
                    "noul": 0.05 if is_defect else 0.95,
                    "confidence": self.default_confidence,
                }
            elif qtype == "score":
                criteria = q_payload.get("criteria", [])
                max_score = float(max(len(criteria) - 1, 1))
                top_val = max(0.0, max_score - 0.1)
                answers[key] = {
                    "type": "score",
                    "score": top_val,
                    "probabilities": {
                        str(i): (0.9 if i == int(max_score) else 0.05)
                        for i in range(len(criteria))
                    },
                    "confidence": self.default_confidence,
                }
            elif qtype == "choice":
                criteria = q_payload.get("criteria", {})
                options = sorted(criteria.keys())
                if "balanced" in criteria:
                    chosen = "balanced"
                elif "central_concept" in criteria:
                    chosen = "central_concept"
                elif "nontrivial_derivation" in criteria:
                    chosen = "nontrivial_derivation"
                else:
                    chosen = options[0]
                other_prob = (
                    0.05 / max(len(options) - 1, 1) if len(options) > 1 else 0.0
                )
                probs = {
                    opt: (0.95 if opt == chosen else other_prob) for opt in options
                }
                answers[key] = {
                    "type": "choice",
                    "choice": chosen,
                    "probabilities": probs,
                    "confidence": self.default_confidence,
                }
            else:
                raise ValueError(f"Unsupported question type in mock: {qtype!r}")

        return _MockDecisionResponse(answers=answers)


class MockGenAIClient:
    """Drop-in offline replacement for `google.genai.Client`."""

    def __init__(
        self,
        overrides: dict[str, DecisionAnswer | dict[str, Any]] | None = None,
        *,
        default_confidence: float = 0.95,
    ) -> None:
        self.decisions = MockDecisionsResource(
            overrides=dict(overrides or {}),
            default_confidence=default_confidence,
        )


# Auto-load `.env` once on import (populating only unset os.environ keys).
load_dotenv()

__all__ = [
    "DECISIONS_API_VERSION",
    "DEFAULT_DECISION_MODEL",
    "DecisionClient",
    "DecisionsResourceProtocol",
    "GenAIClientProtocol",
    "MockDecisionsResource",
    "MockGenAIClient",
    "build_decision_input",
    "evaluate_document_questions",
    "load_dotenv",
]
