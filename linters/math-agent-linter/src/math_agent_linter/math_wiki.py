"""Source-backed theorem cards shared by mathematical authors and section checks."""
import hashlib
import re
import shlex
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .catalog import make_question_key
from .models import ParsedDocument, QuestionSpec
from .parser.references import _find_enclosing_macro_start, _scan_label_definitions

WIKI_PATH = Path("rules/math-wiki.json")


class TheoremCard(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    label: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9:_-]*$")
    source: str
    statement: str = Field(min_length=1)
    assumptions: list[str] = Field(min_length=1)
    conclusion: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)

    def matches(self, text: str) -> bool:
        for term in (self.label, *self.aliases):
            if not term:
                continue
            # Korean topic names often carry case particles directly after the noun.
            if re.search(r"[가-힣]$", term) and term in text:
                return True
            if re.search(r"(?<![\w-])" + re.escape(term) + r"(?![\w-])", text, re.I):
                return True
        return False


def _parse_cards(data: bytes) -> list[TheoremCard]:
    cards = TypeAdapter(list[TheoremCard]).validate_json(data)
    labels = set()
    for card in cards:
        if card.label in labels:
            raise ValueError(f"Duplicate wiki label: {card.label}")
        labels.add(card.label)
    return cards


def _source_path(root: Path, card: TheoremCard) -> Path:
    source = (root / card.source).resolve()
    if Path(card.source).is_absolute() or not source.is_relative_to(root) or source.suffix != ".typ":
        raise ValueError(f"Invalid wiki source: {card.source}")
    return source


def _label_offsets(text: str, *, skip_multiline_refs: bool = False) -> dict[str, list[int]]:
    offsets: dict[str, list[int]] = {}
    for kind, start, _, label in _scan_label_definitions(text, skip_multiline_refs=skip_multiline_refs):
        if kind == "angle_label":
            offsets.setdefault(label, []).append(start)
    return offsets


def _statement_matches(card: TheoremCard, text: str, anchors: list[int]) -> bool:
    if len(anchors) != 1:
        return False
    # Check the text immediately before the actual label, allowing line wrapping.
    before_label = " ".join(text[:anchors[0]].split())
    return before_label.endswith(" ".join(card.statement.split()))


def load_cards(root: Path, *, candidate: bytes | None = None) -> list[TheoremCard]:
    root = root.resolve()
    path = root / WIKI_PATH
    if candidate is None and not path.exists():
        return []
    cards = _parse_cards(candidate if candidate is not None else path.read_bytes())
    sources: dict[Path, tuple[str, dict[str, list[int]]]] = {}
    for card in cards:
        source = _source_path(root, card)
        if source not in sources:
            text = source.read_text(encoding="utf-8")
            sources[source] = (text, _label_offsets(text))
        text, offsets = sources[source]
        if not _statement_matches(card, text, offsets.get(card.label, [])):
            raise ValueError(
                f"Review stale theorem card {card.label} in {path}. "
                f"Run math-runner wiki propose --repo-root {shlex.quote(str(root))} to prepare a refresh."
            )
    return cards


def inspect_cards(root: Path, *, baseline: bytes | None = None,
                  source_reader: Callable[[Path], bytes] | None = None) -> dict:
    """Return the old cards and exact current statements for changed, resolvable anchors."""
    root = root.resolve()
    path = root / WIKI_PATH
    if baseline is None and not path.exists():
        return {"wiki_sha256": None, "source_sha256": {}, "cards": [], "changes": []}
    data = path.read_bytes() if baseline is None else baseline
    cards = _parse_cards(data)
    sources: dict[Path, tuple[str, dict[str, list[int]]] | None] = {}
    digests = {}
    changes = []
    for card in cards:
        source = _source_path(root, card)
        if source not in sources:
            try:
                raw = source_reader(source) if source_reader else source.read_bytes()
            except FileNotFoundError:
                sources[source] = None
            else:
                text = raw.decode("utf-8")
                sources[source] = (text, _label_offsets(text, skip_multiline_refs=baseline is not None))
                digests[str(source.relative_to(root))] = hashlib.sha256(raw).hexdigest()
        snapshot = sources[source]
        change = {"label": card.label, "source": card.source}
        if snapshot is None:
            change["problem"] = "missing_source"
        else:
            text, offsets = snapshot
            anchors = offsets.get(card.label, [])
            if _statement_matches(card, text, anchors):
                continue
            if len(anchors) != 1:
                change["problem"] = "missing_label" if not anchors else "ambiguous_label"
            else:
                end = len(text[:anchors[0]].rstrip())
                start = _find_enclosing_macro_start(text, 0, end)
                if start is None:
                    change["problem"] = "unsupported_statement"
                else:
                    change["statement"] = text[start:end]
                    change["line"] = text.count("\n", 0, start) + 1
        changes.append(change)
    return {
        "wiki_sha256": hashlib.sha256(data).hexdigest(),
        "source_sha256": digests,
        "cards": [card.model_dump() for card in cards],
        "changes": changes,
    }


def application_questions(doc: ParsedDocument, cards: list[TheoremCard],
                          lines: tuple[int, int] | None) -> list[QuestionSpec]:
    questions = []
    for block in doc.blocks:
        if block.kind != "P" or (lines and (block.line_end < lines[0] or block.line_start > lines[1])):
            continue
        for i, card in enumerate(cards):
            if not card.matches(block.text):
                continue
            evidence = (f"{card.source} <{card.label}>. Hypotheses: {'; '.join(card.assumptions)}. "
                        f"Conclusion: {card.conclusion}. Source statement: {card.statement}")
            template = f"P_wiki_application_{i}"
            questions.append(QuestionSpec(
                key=make_question_key(block.block_id, template), template_id=template,
                block_id=block.block_id, group="P", qtype="choice", direction="application",
                instructions=f"Classify how [{block.block_id}] uses this theorem. "
                             f"Evaluate this exact passage: {block.text.strip()}\n"
                             f"Include earlier premises still in scope and premises explicitly stated "
                             f"in the passage. Treat each independent case separately. {evidence}",
                criteria={
                    "compatible": "The passage mentions the result, qualifies the conclusion, "
                                  "or gives a justified application.",
                    "converse": "It infers a premise from the conclusion without independent justification.",
                    "missing_premise": "It infers the usual conclusion with an unestablished "
                                       "or violated hypothesis.",
                },
                prescription=f"Draft: {block.text.strip()}\nEvidence: {evidence}",
            ))
    return questions
