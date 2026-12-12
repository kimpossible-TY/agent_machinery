"""Source-backed theorem cards shared by mathematical authors and section checks."""
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .catalog import make_question_key
from .models import ParsedDocument, QuestionSpec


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


def load_cards(root: Path) -> list[TheoremCard]:
    path = root / "rules/math-wiki.json"
    if not path.exists():
        return []
    cards = TypeAdapter(list[TheoremCard]).validate_json(path.read_bytes())
    sources: dict[Path, str] = {}
    labels: set[str] = set()
    for card in cards:
        source = (root / card.source).resolve()
        if not source.is_relative_to(root.resolve()) or source.suffix != ".typ":
            raise ValueError(f"Invalid wiki source: {card.source}")
        if card.label in labels:
            raise ValueError(f"Duplicate wiki label: {card.label}")
        labels.add(card.label)
        if source not in sources:
            sources[source] = " ".join(source.read_text(encoding="utf-8").split())
        anchor = f"<{card.label}>"
        # Match the whole stored statement up to its label, allowing line wrapping.
        statement = " ".join(card.statement.split())
        actual = sources[source]
        if actual.count(anchor) != 1 or not any(statement + gap + anchor in actual for gap in (" ", "")):
            raise ValueError(f"Review stale theorem card {card.label} in {path}")
    return cards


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
