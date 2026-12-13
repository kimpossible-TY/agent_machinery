"""Trace stale theorem cards to concrete uses before refreshing the wiki."""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
import os
from pathlib import Path
import re

from ..math_wiki import WIKI_PATH, inspect_cards
from ..parser.blocks import LineIndex, extract_blocks, parse_macro_call
from ..parser.references import _SKIP_DIRS, _scan_label_definitions, _scan_reference_occurrences
from .engine import Plan, ReviewError, digest, read_bytes, verdict
from .evidence import changes as text_changes

CHANGE = {
    "stronger_premises": "The current result requires a genuinely stronger assumption for the same conclusion.",
    "weaker_premises": "The current result relaxes a requirement for the same conclusion.",
    "conclusion_changed": "The conclusion or scope changes materially, possibly together with the assumptions.",
    "equivalent": "Only notation, wording, proof or an equivalent reformulation changed.",
    "unclear": "The two formulations cannot be compared safely from these statements.",
}
APPLICATION = {
    "supported": "The consumer establishes the current assumptions and uses only the current conclusion.",
    "missing_premise": "The inference relies on an assumption not established in the consumer.",
    "contradiction": "A current hypothesis is explicitly false in the consumer's setting.",
    "unsupported_conclusion": "The consumer infers a conclusion no longer supplied, or reverses the implication.",
    "mention_only": "The passage only mentions the theorem or is unrelated to its application.",
    "unclear": "The local evidence does not establish what is used or which assumptions hold.",
}
URGENT = {"contradiction", "missing_premise", "unsupported_conclusion"}


@dataclass(frozen=True)
class Site:
    source: str
    line: int
    column: int
    owner: str | None
    kind: str
    context: dict

    def location(self):
        return {"source": self.source, "line": self.line, "column": self.column,
                "consumer": self.owner, "match": self.kind, "truncated": self.context["truncated"]}


def _snapshot(root):
    def raise_walk_error(error):
        raise error

    files = {}
    size = 0
    for directory, dirs, names in os.walk(root, onerror=raise_walk_error):
        base = Path(directory)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in _SKIP_DIRS
                         and not (base / d).is_symlink())
        for name in sorted(names):
            source = base / name
            if not name.endswith(".typ") or name.startswith(".") or source.is_symlink():
                continue
            raw = read_bytes(source)
            size += len(raw)
            if size > 32 * 1024 * 1024 or len(files) >= 2000:
                raise ReviewError("Project exceeds the 2000 file or 32 MiB review limit")
            files[source] = raw
    return files


def _term_index(cards):
    lookup = defaultdict(set)
    for label, card in cards.items():
        for term in card["aliases"]:
            if term.strip():
                lookup[term.strip().casefold()].add(label)
    if not lookup:
        return lookup, None
    if sum(map(len, lookup)) > 16000:
        raise ReviewError("Too many aliases. Select specific labels")
    terms = sorted(lookup, key=len, reverse=True)
    parts = [re.escape(t) + ("" if re.search(r"[가-힣]$", t) else r"(?![\w-])") for t in terms]
    return lookup, re.compile(r"(?<![\w#@<-])(?:" + "|".join(parts) + ")", re.I)


def _site(source, text, li, blocks, start, end, kind):
    line = li.offset_to_line(start)
    parent = min((b for b in blocks if b.metadata["start_offset"] <= start < b.metadata["end_offset"]),
                 key=lambda b: b.metadata["end_offset"] - b.metadata["start_offset"], default=None)
    if parent:
        left, right = parent.metadata["start_offset"], parent.metadata["end_offset"]
        call = parse_macro_call(text, left, right)
        # A scoped tag may have the same spelling as a global theorem elsewhere.
        owner = call.tag if call and call.tag and text[call.end:call.tag_end].lstrip().startswith("<") else None
        statement = text[left:call.tag_end] if call and call.name != "proof" else ""
    else:
        first, last = max(1, line-4), min(li.num_lines, line+2)
        left, right = li.line_to_start_offset(first), li.line_to_end_offset(last)
        owner, statement = None, ""
    context = {
        "enclosing_statement": statement[:1800] if start - left > 3200 else "",
        "preceding": text[max(left, start-3200):start], "use": text[start:end],
        "following": text[end:min(right, end+1000)],
        "truncated": start - left > 3200 or right - end > 1000,
    }
    return Site(source, line, start - li.line_to_start_offset(line) + 1, owner, kind, context)


def _references(root, files, aliases):
    lookup, pattern = _term_index(aliases)
    definitions, uses = Counter(), defaultdict(list)
    for source, raw in files.items():
        text = raw.decode("utf-8")
        labels_in_file = _scan_label_definitions(text, skip_multiline_refs=True)
        definitions.update(name for kind, _, _, name in labels_in_file if kind == "angle_label")
        refs = _scan_reference_occurrences(text, include_native=True, named_terms=pattern)
        if not refs:
            continue
        name = str(source.relative_to(root))
        blocks = [b for b in extract_blocks(text, include_offsets=True) if b.kind == "B"]
        li = LineIndex(text)
        for start, end, syntax, target, project in refs:
            if project is not None:
                continue
            if syntax.startswith(("@", "#ref(")):
                labels, kind = [target], "reference"
            elif target == syntax:
                labels, kind = sorted(lookup[target.casefold()]), "alias"
            else:
                # Scoped #(s.ref) keys are not global theorem labels.
                continue
            for label in labels:
                site = _site(name, text, li, blocks, start, end, kind)
                if site.owner != label:
                    uses[label].append(site)
    return definitions, uses


def _downstream(label, definitions, uses):
    """Shortest paths only. A candidate reached through a name alone cannot propagate."""
    seen = {label}
    queue = deque([(label, [label])])
    result = []
    while queue:
        target, chain = queue.popleft()
        for site in uses[target]:
            if site.kind != "reference":
                continue
            if target != label and site.owner != label:
                result.append({**site.location(), "via": chain, "distance": len(chain)})
            if site.owner and site.owner not in seen and definitions[site.owner] == 1:
                seen.add(site.owner)
                queue.append((site.owner, chain + [site.owner]))
    return result



def _enqueue(plan, card, change, sites):
    keys = []
    for i in range(0, len(sites), 4):
        data = {
            "previous_statement": card["statement"],
            "previous_assumptions": card["assumptions"],
            "previous_conclusion": card["conclusion"],
            "current_statement": change["statement"],
        }
        questions = []
        if i == 0:
            questions.append(("change", "Compare the old and current theorem, taking the statements as "
                              "authoritative. Classify the mathematical change independently of its uses.", CHANGE))
        for n, site in enumerate(sites[i:i+4]):
            key = f"consumer_{n}"
            data[key] = site.context
            questions.append(("application", f"Check only the marked use in {key} against the current statement. "
                              "Reconstruct the substitution and check every hypothesis, quantifier and conclusion. "
                              "Use premises in force at this step, never borrow evidence from other consumers. "
                              "If an omitted context may contain a needed premise, choose unclear. A name alone "
                              "does not imply an application.", APPLICATION))
        keys.extend(plan.add(data, questions))
    return keys[0], keys[1:]


def impact(root: Path, *, baseline=None, labels=(), include_aliases=False, offset=0, limit=20, **options):
    root = root.resolve(strict=True)
    if not root.is_dir() or not 1 <= limit <= 20 or offset < 0:
        raise ReviewError("Select a project directory, a nonnegative offset and a limit from 1 to 20")
    wiki = baseline or root / WIKI_PATH
    if baseline is None and wiki.parent.is_symlink():
        raise ReviewError("Expected a project-local rules directory")
    missing = baseline is None and not wiki.exists()
    raw = b"[]" if missing else read_bytes(wiki)
    files = {} if missing else _snapshot(root)

    def from_snapshot(source):
        if source not in files:
            raise FileNotFoundError
        return files[source]

    inspected = inspect_cards(root, baseline=raw, source_reader=from_snapshot)
    cards = {card["label"]: card for card in inspected["cards"]}
    if set(labels) - cards.keys():
        raise ReviewError("Unknown baseline theorem label")
    changes = [dict(item) for item in inspected["changes"] if not labels or item["label"] in labels]
    aliases = {c["label"]: cards[c["label"]] for c in changes} if include_aliases else {}
    definitions, uses = _references(root, files, aliases) if changes else (Counter(), defaultdict(list))
    sources = {str(p.relative_to(root)): digest(body) for p, body in files.items()}
    results = []
    candidates = []
    for item in changes:
        label = item["label"]
        if definitions[label] > 1:
            item["problem"] = "ambiguous_label"
        found = uses[label]
        result = {"label": label, "source": item["source"], "line": item.get("line"),
                  "problem": item.get("problem"), "direct_count": len(found), "uses": [],
                  "indirect": _downstream(label, definitions, uses) if not item.get("problem") else []}
        if item.get("problem"):
            result["unresolved_uses"] = [s.location() for s in found]
        else:
            result["text_changes"] = text_changes(cards[label]["statement"], item["statement"],
                                                  first_after=item["line"])
            candidates.extend((label, site) for site in found)
        results.append(result)
    if offset and offset >= len(candidates):
        raise ReviewError("Offset outside the selection")
    selected = defaultdict(list)
    for label, site in candidates[offset:offset + limit]:
        selected[label].append(site)
    scope = {"baseline_sha256": None if missing else digest(raw), "snapshot_sha256": digest(sources),
             "file_count": len(files), "include_aliases": include_aliases, "labels": sorted(set(labels)),
             "offset": offset, "total": len(candidates), "selected": sum(map(len, selected.values())),
             "next_offset": offset + limit if offset + limit < len(candidates) else None}
    plan = Plan("impact", scope=scope)
    tasks = {change["label"]: _enqueue(plan, cards[change["label"]], change, selected[change["label"]])
             for change in changes if selected[change["label"]]}
    report, answers = plan.evaluate(**options)
    for result in results:
        label = result["label"]
        if label not in tasks:
            continue
        change_key, keys = tasks[label]
        result["change"] = {**verdict(answers, change_key), "question": change_key}
        for site, key in zip(selected[label], keys, strict=True):
            status = verdict(answers, key)
            choice = status["choice"]
            priority = ("first" if choice in URGENT else "lower" if choice in ("supported", "mention_only")
                        else "inspect")
            result["uses"].append({**site.location(), "question": key, **status, "priority": priority})
        result["uses"].sort(key=lambda u: ("first", "inspect", "lower").index(u["priority"]))
    if report["status"] == "no_candidates":
        report["reason"] = ("missing_wiki" if missing else "no_changes" if not changes else
                            "unresolved_changes" if any(r["problem"] for r in results) else "no_detected_uses")
    return {**report, "scope": scope, "changes": results}
