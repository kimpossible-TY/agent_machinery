"""Blind exercises and separate supervision. Nothing in the encoder receives a Record."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import fsum

from ..files import digest

PRETEXT = ("symbol", "subgraph", "reference")
RANK = (*PRETEXT, "annotation")
BIO = ("cancel", "brace")
SET = ("color", "distribute", "transpose")
TASKS = (*RANK, *BIO, *SET)
RESTORE = ("annotation", *BIO, "color")
MASK = "<mask>"
BANK_SIZE = 12


def word(value):
    """Use only the spelling of a visible token, never a tag, file or occurrence ID."""
    return digest(value.encode())


@dataclass(frozen=True, slots=True)
class View:
    task: str
    query: tuple[str, ...]
    options: tuple[tuple[str, ...], ...] = ()
    rows: tuple[int, ...] = ()
    align: tuple[int, ...] = ()
    expressions: tuple[tuple[int, int], ...] = ()

    def __post_init__(self):
        n = len(self.query)
        if self.task not in TASKS or not n or n > 2048 or len(self.options) > 128:
            raise ValueError("Invalid blinded task or length")
        if self.task in BIO:
            if self.options or len(self.rows) != n or len(self.align) != n:
                raise ValueError("A range task requires only a clean token layout")
            if any(not 0 <= a < b <= n for a, b in self.expressions):
                raise ValueError("Invalid syntax interval")
        elif (len(self.options) < 2 or not all(self.options) or self.rows or self.align or self.expressions
              or any(len(option) > 2048 for option in self.options)):
            raise ValueError("Use a query and at least two nonempty options")

    def signature(self):
        return digest([self.task, self.query, sorted(self.options), self.rows, self.align, self.expressions])


@dataclass(frozen=True, slots=True)
class Origin:
    collection: str
    topic: str
    lineage: str
    equation: str
    cluster: str
    content: str


@dataclass(frozen=True, slots=True)
class Record:
    view: View
    answer: tuple[int, ...]
    origin: Origin
    evidence: str
    # Privileged, source-order comparison only. No such attribute enters a learned feature.
    controls: tuple[tuple[str, tuple[float, ...]], ...] = ()

    def __post_init__(self):
        if self.view.task in RANK:
            if len(self.answer) != 1 or not 0 <= self.answer[0] < len(self.view.options):
                raise ValueError("Invalid target slot")
        else:
            size = len(self.view.query) if self.view.task in BIO else len(self.view.options)
            classes = 3 if self.view.task in BIO else 2
            if len(self.answer) != size or any(x not in range(classes) for x in self.answer):
                raise ValueError("Invalid range or correspondence supervision")
        if any(len(values) != len(self.view.options) for _, values in self.controls):
            raise ValueError("A source control must rank the same options")


@dataclass(frozen=True, slots=True)
class Hole:
    task: str
    query: tuple[str, ...]
    target: tuple[str, ...]
    origin: Origin
    evidence: str


class Pool:
    """A fold before choosing the masked-symbol vocabulary or excluding repeated questions."""

    def __init__(self):
        self.records = []
        self.holes = []
        self.omitted = Counter()
        self.origins = []

    def skip(self, task, reason):
        self.omitted[task, reason] += 1

    def cut(self, predicate):
        other = Pool()
        other.origins = [o for o in self.origins if predicate(o)]
        other.records = [r for r in self.records if predicate(r.origin)]
        other.holes = [h for h in self.holes if predicate(h.origin)]
        return other


def vocabulary(train):
    """The held-out author, fold and answers play no part in the candidate vocabulary."""
    result = {}
    for task in ("symbol", "subgraph"):
        count = Counter(h.target for h in train.holes if h.task == task)
        result[task] = tuple(sorted(count, key=lambda k: (-count[k], k))[:BANK_SIZE])
    return result


def reserve(pool, records):
    return {name: sorted({getattr(x, name) for x in pool.origins}) for name in
            ("topic", "cluster", "lineage", "content")} | {
                "questions": sorted({r.view.signature() for r in records})}


def prepare(pool, bank, earlier=None):
    """Drop later repeats, including questions made identical by stripping the markup."""
    omitted = Counter(pool.omitted)
    records = []
    candidates = list(pool.records)
    for hole in pool.holes:
        options = bank[hole.task]
        if len(options) < 2 or hole.target not in options:
            omitted[hole.task, "outside_training_bank"] += 1
            continue
        view = View(hole.task, hole.query, options)
        candidates.append(Record(view, (options.index(hole.target),), hole.origin, hole.evidence))
    seen = {k: set(v) for k, v in (earlier or {}).items()}
    for row in candidates:
        if seen:
            if any(getattr(row.origin, k) in seen[k] for k in ("topic", "lineage", "cluster", "content")):
                omitted[row.view.task, "repeated_source"] += 1
                continue
            if row.view.task == "reference" and any(digest(option) in seen["content"]
                                                    for option in row.view.options):
                omitted[row.view.task, "repeated_reference_option"] += 1
                continue
            if row.view.signature() in seen["questions"]:
                omitted[row.view.task, "repeated_mask"] += 1
                continue
        records.append(row)
    counts = Counter(r.view.task for r in records)
    report = {}
    for task in sorted(set(counts) | {t for t, _ in omitted}):
        reasons = {k: v for (t, k), v in sorted(omitted.items()) if t == task}
        total = counts[task] + sum(reasons.values())
        report[task] = {"eligible": counts[task], "inventory": total,
                        "coverage": counts[task]/total if total else None, "omitted": reasons}
    return records, report


def weights(records, balanced=True):
    """Always equal tasks. Inside each, compare question, display and topic weighting."""
    if balanced not in (True, False, "display"):
        raise ValueError("Unknown weighting")
    topics, units, counts = defaultdict(set), defaultdict(set), Counter()
    displays = defaultdict(set)
    tasks = Counter()
    for r in records:
        task, o = r.view.task, r.origin
        topics[task].add(o.topic)
        displays[task].add(o.equation)
        units[task, o.topic].add(o.equation)
        counts[task, o.topic, o.equation] += 1
        tasks[task] += 1
    result = []
    for r in records:
        task, o = r.view.task, r.origin
        count = counts[task, o.topic, o.equation]
        n = len(topics[task])*len(units[task, o.topic])*count if balanced else tasks[task]
        if balanced == "display":
            n = len(displays[task])*count
        result.append(1/(n*len(tasks)))
    return result


def ambiguity(rows):
    """Descriptive only. Never select evaluation questions using the observed answers."""
    groups = defaultdict(Counter)
    for row in rows:
        v = row.view
        if v.task in RANK:
            target = v.options[row.answer[0]]
        elif v.task in SET:
            target = tuple(sorted(t for t, hit in zip(v.options, row.answer, strict=True) if hit))
        else:
            target = row.answer
        groups[v.signature()][target] += 1
    conflicts = [g for g in groups.values() if len(g) > 1]
    return {"distinct_masks": len(groups), "conflicting_masks": len(conflicts),
            "conflicting_questions": sum(sum(g.values()) for g in conflicts),
            "empirical_query_exact_ceiling": sum(max(g.values()) for g in groups.values())/len(rows)}


def concentration(records):
    report = {}
    for task in sorted({r.view.task for r in records}):
        rows = [r for r in records if r.view.task == task]
        by_topic = Counter(r.origin.topic for r in rows)
        def mass(mode):
            pairs = list(zip(rows, weights(rows, mode), strict=True))
            return {k: fsum(w for r, w in pairs if r.origin.topic == k) for k in sorted(by_topic)}
        masses = mass(True)
        by_display = mass("display")
        report[task] = {"questions": len(rows), "displays": len({r.origin.equation for r in rows}),
                        "topics": len(masses), "per_topic": dict(by_topic), "ambiguity": ambiguity(rows),
                        "topic_weight": masses,
                        "max_question_share": max(by_topic.values())/len(rows),
                        "max_balanced_share": max(masses.values()),
                        "max_display_share": max(by_display.values()), "display_weight": by_display,
                        "effective_topics_display": 1/fsum(x*x for x in by_display.values()),
                        "effective_topics_before": len(rows)**2 / sum(x*x for x in by_topic.values()),
                        "effective_topics_after": 1/fsum(x*x for x in masses.values())}
    return report
