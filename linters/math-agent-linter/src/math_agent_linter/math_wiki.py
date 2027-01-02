"""Source-backed theorem cards shared by mathematical authors and section checks."""
import hashlib
import os
import stat
import re
import shlex
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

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


MAX_WIKI_BYTES = 2 * 1024 * 1024


def read_project_file(root: Path, relative: Path) -> bytes:
    """Open each component relative to its verified parent, without following links."""
    if relative.is_absolute() or ".." in relative.parts or not relative.name:
        raise ValueError("Expected a project-local wiki path")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with ExitStack() as stack:
        parent = os.open(root, flags | os.O_DIRECTORY)
        stack.callback(os.close, parent)
        for component in relative.parts[:-1]:
            parent = os.open(component, flags | os.O_DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(relative.name, flags, dir_fd=parent)
        stack.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular wiki or Typst file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_WIKI_BYTES + 1)
    if len(raw) > MAX_WIKI_BYTES:
        raise ValueError("Wiki or Typst file exceeds 2 MiB")
    return raw


def read_project_wiki(root: Path) -> bytes | None:
    try:
        return read_project_file(root, WIKI_PATH)
    except FileNotFoundError:
        return None


def _parse_cards(data: bytes) -> list[TheoremCard]:
    if len(data) > MAX_WIKI_BYTES:
        raise ValueError("Wiki exceeds 2 MiB")
    try:
        cards = TypeAdapter(list[TheoremCard]).validate_json(data)
    except ValidationError:
        raise ValueError("Invalid theorem card JSON or schema") from None
    labels = set()
    for card in cards:
        if card.label in labels:
            raise ValueError("Duplicate wiki label")
        labels.add(card.label)
    return cards


def _source_path(root: Path, card: TheoremCard) -> Path:
    relative = Path(card.source)
    if relative.is_absolute() or ".." in relative.parts or relative.suffix != ".typ":
        raise ValueError("Invalid wiki source")
    return root / relative


def _label_offsets(text: str) -> dict[str, list[int]]:
    offsets: dict[str, list[int]] = {}
    for kind, start, _, label in _scan_label_definitions(text):
        if kind == "angle_label":
            offsets.setdefault(label, []).append(start)
    return offsets


def _statement_at(text: str, anchors: list[int]) -> tuple[int, str] | None:
    if len(anchors) != 1:
        return None
    end = len(text[:anchors[0]].rstrip())
    start = _find_enclosing_macro_start(text, 0, end)
    return None if start is None else (start, text[start:end])


def _statement_matches(card: TheoremCard, statement: tuple[int, str] | None) -> bool:
    # Keep the exact macro text. A newline can end a comment or create a
    # paragraph, and whitespace inside strings and raw content is significant.
    return statement is not None and statement[1] == card.statement


def load_cards(root: Path, *, candidate: bytes | None = None,
               source_reader: Callable[[Path], bytes] | None = None) -> list[TheoremCard]:
    root = root.resolve()
    path = root / WIKI_PATH
    data = read_project_wiki(root) if candidate is None else candidate
    if data is None:
        return []
    cards = _parse_cards(data)
    sources: dict[Path, tuple[str, dict[str, list[int]]]] = {}
    for card in cards:
        source = _source_path(root, card)
        if source not in sources:
            raw = source_reader(source) if source_reader else read_project_file(root, source.relative_to(root))
            text = raw.decode("utf-8")
            sources[source] = (text, _label_offsets(text))
        text, offsets = sources[source]
        if not _statement_matches(card, _statement_at(text, offsets.get(card.label, []))):
            raise ValueError(
                f"Review stale theorem card {card.label} in {path}. "
                f"Run math-runner wiki propose --repo-root {shlex.quote(str(root))} to prepare a refresh."
            )
    return cards


def inspect_cards(root: Path, *, baseline: bytes | None = None,
                  source_reader: Callable[[Path], bytes] | None = None) -> dict:
    """Return the old cards and exact current statements for changed, resolvable anchors."""
    root = root.resolve()
    data = read_project_wiki(root) if baseline is None else baseline
    if data is None:
        return {"wiki_sha256": None, "source_sha256": {}, "cards": [], "changes": []}
    cards = _parse_cards(data)
    sources: dict[Path, tuple[str, dict[str, list[int]]] | None] = {}
    digests = {}
    changes = []
    for card in cards:
        source = _source_path(root, card)
        if source not in sources:
            try:
                raw = source_reader(source) if source_reader else read_project_file(root, source.relative_to(root))
            except FileNotFoundError:
                sources[source] = None
            else:
                text = raw.decode("utf-8")
                sources[source] = (text, _label_offsets(text))
                digests[str(source.relative_to(root))] = hashlib.sha256(raw).hexdigest()
        snapshot = sources[source]
        change = {"label": card.label, "source": card.source}
        if snapshot is None:
            change["problem"] = "missing_source"
        else:
            text, offsets = snapshot
            anchors = offsets.get(card.label, [])
            statement = _statement_at(text, anchors)
            if _statement_matches(card, statement):
                continue
            if len(anchors) != 1:
                change["problem"] = "missing_label" if not anchors else "ambiguous_label"
            elif statement is None:
                change["problem"] = "unsupported_statement"
            else:
                start, change["statement"] = statement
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
