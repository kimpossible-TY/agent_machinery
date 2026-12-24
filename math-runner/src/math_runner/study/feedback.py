"""Local reader observations. A rejection is evidence about both endpoints, never a tie."""
from __future__ import annotations

from collections import Counter
import csv
import io
import math

from .design import AXES, design
from .files import decode, digest, read

CHOICES = {"A": "A", "B": "B", "tie": "동등", "reject_both": "둘 다 별로", "unclear": "판단 보류"}
_ALIASES = {**{k: k for k in CHOICES}, **{v: k for k, v in CHOICES.items()},
            "a": "A", "b": "B", "판단 불가": "unclear", "둘 다 비선호": "reject_both", "": "pending"}
RELATIVE = ("A", "B", "tie")


def _rows(raw):
    try:
        table = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True))
    except csv.Error as exc:
        raise ValueError("Malformed reader CSV") from exc
    if not table or table[0] != ["id", "choice", "reason", "seconds"]:
        raise ValueError("Expected CSV header id,choice,reason,seconds")
    rows = {}
    for fields in table[1:]:
        if len(fields) != 4:
            raise ValueError("Expected four CSV columns")
        number, answer, _, duration = (x.strip() for x in fields)
        if not number or number in rows or answer not in _ALIASES:
            raise ValueError("Unknown choice, missing id or duplicate response")
        seconds = float(duration) if duration else None
        if seconds is not None and (not math.isfinite(seconds) or seconds < 0):
            raise ValueError("Reading time must be finite and nonnegative")
        rows[number] = _ALIASES[answer], seconds
    return rows


def _overrides(path, answers_hash, key_hash):
    if not path:
        return {}
    doc = decode(read(path))
    if (not isinstance(doc, dict) or doc.get("answers_sha256") != answers_hash
            or doc.get("reader_key_sha256") != key_hash or not isinstance(doc.get("choices"), dict)
            or any(v != "reject_both" for v in doc["choices"].values())):
        raise ValueError("Clarifications must bind this CSV and key and confirm explicit rejections")
    return doc["choices"]


def _bind(key, reports):
    # Discover the topic by the passage digests, not the order of command-line paths.
    if not isinstance(key, list) or not key:
        raise ValueError("Expected a nonempty array of reader pairs")
    mapping, ids, pairs = {}, set(), set()
    for row in key:
        if not isinstance(row, dict):
            raise ValueError("Invalid reader key entry")
        uid, slot, a, b = (row.get(k) for k in ("id", "slot", "a", "b"))
        if (not isinstance(uid, str) or not uid or uid in ids or type(slot) is not int or slot < 0
                or any(type(i) is not int or not 0 <= i < 13 for i in (a, b)) or a == b):
            raise ValueError("Invalid reader id, slot or endpoints")
        ids.add(uid)
        matches = [i for i, r in enumerate(reports) if len(r["passage_sha256"]) == 13
                   and r["passage_sha256"][a] == row.get("a_sha256")
                   and r["passage_sha256"][b] == row.get("b_sha256")]
        if len(matches) != 1 or mapping.setdefault(slot, matches[0]) != matches[0]:
            raise ValueError("Reader key does not match the supplied passages")
        edge = (matches[0], min(a, b), max(a, b))
        if edge in pairs:
            raise ValueError("Repeated pair in a single reader form")
        pairs.add(edge)
    if len(set(mapping.values())) != len(mapping):
        raise ValueError("Each reader slot must refer to a different topic")
    return mapping, ids


def _contrasts(rows, points, isolated):
    counts = {axis: Counter() for axis in AXES}
    for row in rows:
        a, b, choice = points[row["a"]], points[row["b"]], row["choice"]
        if (sum(x != y for x, y in zip(a, b)) == 1) != isolated:
            continue
        for axis, x, y in zip(AXES, a, b):
            if x != y:
                outcome = choice
                if choice in ("A", "B"):
                    outcome = "higher" if (x > y) == (choice == "A") else "lower"
                counts[axis][outcome] += 1
    return {k: dict(v) for k, v in counts.items()}


def feedback(reports, key_path, answers_path, clarifications=None):
    raw_key, raw_answers = read(key_path), read(answers_path)
    key_hash, answers_hash = digest(raw_key), digest(raw_answers)
    key, answers = decode(raw_key), _rows(raw_answers)
    mapping, ids = _bind(key, reports)
    changes = _overrides(clarifications, answers_hash, key_hash)
    if ids != answers.keys() or not changes.keys() <= ids:
        raise ValueError("CSV, key and clarification ids do not align")
    rows = []
    for pair in key:
        uid = pair["id"]
        raw, seconds = answers[uid]
        if uid in changes and raw != "unclear":
            raise ValueError("Only an explicit clarification of a prior abstention can be used")
        choice = changes.get(uid, raw)
        topic = mapping[pair["slot"]]
        rows.append({"id": uid, "topic": topic, "a": pair["a"], "b": pair["b"],
                     "recorded": raw, "choice": choice, "seconds": seconds})
    return _summary(rows, [{"reader_key_sha256": key_hash, "answers_sha256": answers_hash}])


def combine(forms):
    """Allow follow-up edges without counting the same pair or question twice."""
    rows, seen, ids = [], set(), set()
    for form in forms:
        for row in form["rows"]:
            edge = row["topic"], min(row["a"],row["b"]), max(row["a"],row["b"])
            if edge in seen or row["id"] in ids:
                raise ValueError("Follow-up uses a repeated id or pair")
            seen.add(edge)
            ids.add(row["id"])
            rows.append(row)
    return _summary(rows, [binding for f in forms for binding in f["forms"]])


def _summary(rows, forms):
    points = design()["points"]
    counts = Counter(r["choice"] for r in rows)
    rejected = {(r["topic"],r[k]) for r in rows if r["choice"] == "reject_both" for k in ("a","b")}
    return {
        "choices": CHOICES, "forms": forms,
        "clarified_ids": [r["id"] for r in rows if r["recorded"] != r["choice"]], "rows": rows,
        "counts": {k: counts[k] for k in (*CHOICES, "pending")},
        "strict_comparisons": counts["A"] + counts["B"],
        "relative_observations": sum(counts[k] for k in RELATIVE),
        "rejected_passage_count": len(rejected),
        "adoption_threshold": None,
        "isolated_contrasts": _contrasts(rows, points, True),
        "joint_contrasts": _contrasts(rows, points, False),
    }
