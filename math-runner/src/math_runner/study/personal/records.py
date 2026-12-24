"""Validate evidence, project measured features, and separate grouped preference splits."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re

from .. import role_model, structure_model
from ..corpus.verify import require
from ..files import digest
from ..numeric import spectrum
from ..writing import label, sha

TRAINING = "math-personal-training-v1"
QUERIES = "math-personal-questions-v1"
ANSWERS = "math-personal-answers-v1"
OUTCOMES = ("A", "B", "tie", "reject_both", "unclear")
CONTEXTS = ("calculation", "proof", "interpretation", "definition", "motivation")
RELATIVE = (*structure_model.DESIGN, "symbolic_density^2", "purpose", "justification")
ADOPTION = (*structure_model.ADOPTION, "missing")
PAIR = {"id", "topic", "family", "context", "a", "b"}
SOLO = {"id", "topic", "family", "context", "passage"}
INSTRUMENTS = ("five", "legacy_four", "clarified_rejection")
PARTITIONS = ("train", "calibration")
# These survey IDs already have commitments. The study importer adds narrower history checks.
RESERVED = re.compile(r"(?:[KLNOP]\d{2}|H(?:0[6-9]|1[0-2])|Z0[1-4])$")


@dataclass(frozen=True)
class Point:
    relative: tuple
    adoption: tuple
    key: str
    trace: dict
    # The previous model is evaluated only on this same measured evidence.
    previous: dict


@dataclass(frozen=True)
class Row:
    uid: str
    topic: str
    family: str
    context: str
    a: Point
    b: Point | None
    choice: str | None = None
    weak: bool = False
    instrument: str = "five"

    def contrast(self):
        return tuple(x-y for x, y in zip(self.a.relative, self.b.relative, strict=True))

    def outcome(self):
        # The old four-way instrument could not distinguish rejection from deferral.
        if self.choice == "unclear" and self.instrument == "legacy_four":
            return "coarsened"
        return self.choice

    def key(self):
        return digest(sorted(pt.key for pt in (self.a, self.b) if pt is not None))

    def bindings(self):
        keys = {"item:"+self.uid.casefold(), "family:"+self.family.casefold(), "topic:"+self.topic.casefold(),
                "pair:"+self.key()}
        for pt in (self.a, self.b):
            if pt is None:
                continue
            keys.add("passage:"+pt.key)
            keys.add("rubric:"+digest(pt.previous["rubric"]))
            if pt.trace.get("equation"):
                keys.add("equation:"+pt.trace["equation"])
            for eq in pt.trace.get("formulas", ()):
                keys.add("formula:"+eq)
        return keys


def project(entry):
    """No outcomes, guesses or text embeddings may be supplied in place of measurements."""
    prior = structure_model.point(entry)
    w = entry["writing"]
    graph = entry["structure"]
    role = role_model.reviewed(entry) if "sentence_roles" in entry else None
    # Zero is neutral in an unmeasured role contrast, never a negative role label.
    v = {**prior, **{k: float(bool(role) and role["arm"] == k) for k in ("purpose", "justification")}}
    trace = {"graph": prior["graph"], "source": w["source_sha256"], "lines": w["lines"],
             "structural_support": graph["support"], "steps": w["steps"],
             "formulas": sorted({step["formula"]["sha256"] for step in w["steps"] if step["formula"]}),
             "equation": role["equation"] if role else None,
             "roles_sha256": role["roles_sha256"] if role else None,
             "arm": role["arm"] if role else None, "roles_measured": role is not None,
             "evidence_hash": digest(entry)}
    return Point(tuple(v[k] for k in RELATIVE), tuple(v[k] for k in ADOPTION),
                 prior["passage"], trace, prior)


def _row(item, lookup, entries, train):
    pair = "passage" not in item
    expected = PAIR if pair else SOLO
    if train:
        expected = expected | ({"choice", "qualified", "partition", "instrument"} if pair else {"choice"})
    require(set(item) == expected and all(label(item[k]) for k in ("id", "topic", "family")) and
            re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item["id"]) and item["context"] in CONTEXTS and
            all(s == " ".join(s.split()) for s in (item["topic"], item["family"])),
            "Use one declared mathematical context, topic, family and unique short ID")
    if train:
        require(not RESERVED.fullmatch(item["id"].upper()), "Reserved or retired item")
    a = lookup[item["a" if pair else "passage"]]
    b = lookup[item["b"]] if pair else None
    if pair:
        require(a.key != b.key and a.previous["rubric"] == b.previous["rubric"] and
                a.trace["roles_measured"] == b.trace["roles_measured"], "Unmatched pair or roles")
        if a.trace["roles_measured"]:
            role_model.match(entries[a.key], entries[b.key])
    y, weak, instrument = item.get("choice"), item.get("qualified", False), item.get("instrument", "five")
    if train and pair:
        require(item["partition"] in PARTITIONS and instrument in INSTRUMENTS and y in OUTCOMES and
                type(weak) is bool and (not weak or y in ("A", "B")) and
                (instrument != "clarified_rejection" or y == "reject_both") and
                (instrument != "legacy_four" or y != "reject_both"), "Invalid comparison observation")
    elif train:
        require(y in ("yes", "no"), "Use explicit binary individual decisions only")
    return Row(item["id"], item["topic"], item["family"], item["context"], a, b, y, weak, instrument)


def union(rows):
    return set().union(*(r.bindings() for r in rows))


def counts(rows):
    pairs = [r for r in rows if r.b]
    return {"pairs": len(pairs), "individual": len(rows)-len(pairs),
            "qualified": sum(r.weak for r in pairs),
            "families": len({r.family for r in pairs}), "topics": len({r.topic for r in pairs}),
            "contexts": dict(Counter(r.context for r in pairs)),
            "events": dict(Counter(r.outcome() for r in pairs if r.choice))}


def read_bundle(data, *, train, reserved=()):
    require(isinstance(data, dict) and set(data) == {"format", "entries", "items"} and
            data["format"] == (TRAINING if train else QUERIES) and isinstance(data["entries"], dict)
            and isinstance(data["items"], list) and 0 < len(data["items"]) <= (512 if train else 128)
            and len(data["entries"]) <= 2*len(data["items"]), "Bad preference bundle")
    entries = data["entries"]
    points = {h: project(e) for h, e in entries.items()}
    require(all(sha(h) and pt.key == h for h, pt in points.items()), "Incorrect passage evidence key")
    training, calibration, used, ids, pairs, anchors = [], [], set(), set(), set(), set()
    families, bindings = {}, {}
    for item in data["items"]:
        r = _row(item, points, entries, train)
        require(r.uid.casefold() not in ids and r.key() not in pairs, "Duplicate ID, passage pair or retest")
        ids.add(r.uid.casefold())
        require(all(bindings.setdefault(key, r.family) == r.family for key in r.bindings()),
                "Repeated evidence must remain in one family")
        pairs.add(r.key())
        topic = r.topic.casefold()
        require(families.setdefault(topic, (r.family, r.context)) == (r.family, r.context),
                "A topic has conflicting context or family")
        if r.b:
            used.update((r.a.key, r.b.key))
        else:
            anchors.add(r.a.key)
        (calibration if item.get("partition") == "calibration" else training).append(r)
    require(used | anchors == set(entries) and not used & anchors, "Unexpected or reused individual passage")
    require(not (union(training) & union(calibration)), "Task or passage overlaps fit and calibration")
    require(not ((union(training) | union(calibration)) & set(reserved)), "Already exposed input")
    if train:
        require(sum(r.b is not None for r in training) >= 2 and len({r.family for r in training if r.b}) >= 2,
                "Use at least two training families")
    return training, calibration


def design(rows):
    eligible = [r for r in rows if r.b and r.choice in ("A", "B", "tie")]
    def describe(part):
        if not part:
            return {"rank": 0, "rows": 0, "columns": len(RELATIVE), "condition_number": None,
                    "changed": {k: 0 for k in RELATIVE}}
        dx = [r.contrast() for r in part]
        return {**spectrum(dx, RELATIVE, include_null_space=True),
                "changed": {k: sum(abs(d[i]) > 1.e-10 for d in dx) for i, k in enumerate(RELATIVE)}}
    def density(part):
        values = [(pt.relative[0]+1)/2 for r in part for pt in (r.a, r.b)]
        return [min(values), max(values)] if values else None

    return {"density_range": {"global": density(eligible), **{
                k: density([r for r in eligible if r.context == k]) for k in CONTEXTS}},
            "overall": describe(eligible),
            "contexts": {k: describe([r for r in eligible if r.context == k]) for k in CONTEXTS}}
