"""Turn masked graph problems into candidate concepts. Never read the correct slot here."""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass

from ..corpus.syntax import local_file
from ..corpus.verify import require
from ..files import decode, digest
from ..learning.data import strip
from ..learning.examples import MASK, Record, View, word

TASKS = ("annotation", "reference")
AXES = ("C4", "C9", "C10", "C12", "C15", "C21")
LEXICAL = ("C4", "C10", "C15")
METHOD = "masked-candidate-evidence-v1"
# Each proxy has a narrower interpretation than the corresponding roadmap question.
_NAMES = (
    "step_reconstruction", "argument_dependency", "prerequisite_recall", "object_identification",
    "formula_translation", "arithmetic_narration", "ambiguous_referent", "unnecessary_motivation",
    "distance", "correspondence_uncertainty", "revisit", "crowding", "cue_mismatch", "page_transition",
    "redundancy", "overcompression", "working_memory", "purpose", "justification", "interpretation",
    "visual_information",
)
PROXIES = {
    "C4": "exclusive_query_token", "C9": "minimum_source_token_gap",
    "C10": "shared_query_token", "C12": "rival_within_one_source_math_token",
    "C15": "repeated_visible_token_pair", "C21": "distinct_declared_style",
}
ROLES = {"C6": "narration", "C18": "purpose", "C19": "justification", "C20": "interpretation"}
NEEDS = {
    "C1": "reviewed_derivation_steps", "C2": "verified_implication", "C3": "reader_recall",
    "C5": "paired_prose_and_formula_review", "C7": "reviewed_referent", "C8": "reader_judgment",
    "C11": "recorded_reader_path", "C13": "reviewed_target_and_render", "C14": "mapped_pages",
    "C16": "reviewed_required_detail", "C17": "independent_behavioral_measure",
}


def catalogue():
    definitions = {}
    for i, name in enumerate(_NAMES, 1):
        k = f"C{i}"
        kind = ("candidate_proxy" if k in PROXIES else "context_only" if k in ROLES else "unmeasured")
        definitions[k] = {"question": name, "kind": kind, "method": METHOD if k in PROXIES else None,
                          "proxy": PROXIES.get(k), "candidate_role": ROLES.get(k), "requires": NEEDS.get(k)}
    return definitions


# As in v0.12 only visible token hashes enter the blind encoder. Suppress layout tokens,
# conjunctions and punctuation for the lexical labels. Keep case, subscripts and digits.
STOP = {MASK} | {word(t) for t in (
    ",", ".", "_", "^", "+", "-", "−", "=", "*", "(", ")", "[", "]", "{", "}", ":", "/",
    "'", "|", "<", ">", "&", "!", "?", "comma", "thin", "quad", "and", "or", "of", "in", "to",
    "on", "the", "with", "as", "is", "for", "an", "at", "by", "from", "then", "it", "its",
)}


def lexical(view: View):
    """Within-option token offsets witness each positive. Pairs never cross the mask."""
    def terms(seq):
        return [(i, s) for i, s in enumerate(seq) if s not in STOP]

    def pairs(seq):
        points = terms(seq)
        return {(x, y): [a, b] for (a, x), (b, y) in zip(points, points[1:]) if MASK not in seq[a:b]}

    q = dict((s, i) for i, s in terms(view.query))
    q_pairs = pairs(view.query)
    freq = Counter(t for option in view.options for t in set(option)-STOP)
    output = []
    for option in view.options:
        shared, unique = [], []
        for i, token in terms(option):
            if token in q:
                (unique if freq[token] == 1 else shared).append([q[token], i])
        repeated = [[q_pairs[p], pos] for p, pos in pairs(option).items() if p in q_pairs]
        output.append({"C4": unique, "C10": shared, "C15": repeated})
    return output


@dataclass(frozen=True)
class Case:
    record: Record
    # One row per candidate. None is unknown, never an observed negative.
    labels: tuple[tuple[int | None, ...], ...]
    evidence: dict

    def __post_init__(self):
        require(self.record.view.task in TASKS and len(self.labels) == len(self.record.view.options)
                and all(len(row) == len(AXES) and all(v is None or type(v) is int and v in (0, 1)
                        for v in row) for row in self.labels), "Wrong concept labels")

    @property
    def view(self):
        return self.record.view

    @property
    def origin(self):
        return self.record.origin

    @property
    def key(self):
        return digest([self.record.evidence, self.view.signature()])


def _start(n):
    return n["span"]["start"]


def _end(n):
    return n["span"]["end"]


def _gap(x, y, starts):
    first, last = sorted((x, y), key=_start)
    if _end(first) > _start(last):
        return None
    return bisect_left(starts, _start(last))-bisect_left(starts, _end(first))


def _location(node):
    return {"node": node["id"], **node["span"]}


def _roles(site, sentences):
    containing = [n for n in sentences if _start(n) <= _start(site) and _end(site) <= _end(n)]
    result = {}
    for k, role in ROLES.items():
        found = [_location(n) for n in containing if role in n["candidate_roles"]]
        result[k] = {"positive_candidates": found, "status": "heuristic" if found else "unknown",
                     "reason": None if found else "no_positive_role_evidence"}
    return result


def observe(view, query_site, terms, starts, styles):
    """Apply the very same observation function to EVERY option, before scoring."""
    require(type(view) is View and len(terms) == len(styles) == len(view.options), "Candidate mismatch")
    distances = [_gap(query_site, obj, starts) for obj in terms]
    assigned = [node["span"]["sha256"] if node else None for node in styles]
    tokens = lexical(view)
    evidence, observed = [], []
    for i, term in enumerate(terms):
        gaps = [_gap(term, other, starts) for j, other in enumerate(terms) if i != j]
        witnesses = tokens[i]
        labels = {key: int(bool(matches)) for key, matches in witnesses.items()}
        missing = {}
        if None in distances:
            missing["C9"] = "overlapping_source_spans"
        else:
            labels["C9"] = int(distances[i] == min(distances))
        if None in gaps:
            missing["C12"] = "overlapping_source_spans"
        else:
            labels["C12"] = int(min(gaps) <= 1)
        if view.task != "annotation":
            missing["C21"] = "not_a_marked_term_task"
        elif None in assigned:
            missing["C21"] = "missing_or_conflicting_explicit_style"
        else:
            labels["C21"] = int(assigned.count(assigned[i]) == 1)
        observed.append(tuple(labels.get(k) for k in AXES))
        evidence.append({"term": _location(term), "style": _location(styles[i]) if styles[i] else None,
                         "gap": distances[i], "rival_gaps": gaps, "matches": witnesses, "missing": missing})
    return tuple(observed), evidence


def _file_cases(rows, graph, meta, annotation_terms, origins):
    nodes = {n["id"]: n for n in graph["nodes"]}
    parts, style_of = defaultdict(list), defaultdict(list)
    for node in nodes.values():
        if node["equation"]:
            parts[node["equation"]].append(node)
    sentences = [n for n in nodes.values() if n["kind"] == "sentence"]
    edges = graph["edges"]
    bodies = {e["from"]: nodes[e["to"]] for e in edges if e["kind"] == "marks" and e["status"] == "specified"}
    ink = {e["to"]: nodes[e["from"]] for e in edges if e["kind"] == "styles" and e["status"] == "specified"}
    for mark, term in bodies.items():
        style_of[term["id"]].append(ink.get(mark))

    def style(term):
        values = style_of[term["id"]]
        if values and all(values) and len({v["span"]["sha256"] for v in values}) == 1:
            return values[0]
        return None

    # Count ordinary display tokens only. Suppress all callout, color and tag attributes.
    clean = {eq: strip(parts[eq], bodies) for eq in origins}
    require(all(clean.values()), "Cannot reconstruct clean equations")
    starts = sorted(a for seq in clean.values() for a, _ in seq.bounds)
    labeled = {e["to"] for e in edges if e["kind"] == "follows_equation"} & set(origins)
    preceding = sorted(labeled, key=lambda k: _start(nodes[k]), reverse=True)
    for row in rows:
        site = nodes[row.evidence]
        if row.view.task == "annotation":
            # Only the correspondence between candidate order and source spans is needed.
            terms = [nodes[k] for k in annotation_terms[row.evidence]]
            require(all(t["equation"] == row.origin.equation for t in terms), "Wrong equation")
        else:
            choices = [k for k in preceding if _end(nodes[k]) <= _start(site)][:4]
            require(tuple(clean[k].tokens for k in choices) == row.view.options, "Changed reference pool")
            terms = [nodes[k] for k in choices]
        labels, details = observe(row.view, site, terms, starts, [style(t) for t in terms])
        source = {"method": METHOD, "project": meta["project"], "path": meta["path"],
                  "source_sha256": meta["sha256"], "site": _location(site),
                  "context": _roles(site, sentences), "candidates": details}
        yield Case(row, labels, source)


def attach(folder, fingerprint, split, pool, records):
    """Reopen verified graphs for this split only. Keep all source spans out of View."""
    index = decode(local_file(folder, "index.json"))
    require(fingerprint == index["fingerprint"] == digest({k: v for k, v in index.items()
                                                          if k != "fingerprint"}), "Changed graph corpus")
    def load(name):
        data = local_file(folder, name, 128 << 20)
        require(digest(data) == index["artifacts"][name], "Changed evidence file")
        return decode(data)

    files = {r["id"]: r for r in load("manifest.json")["files"] if r["status"] == "processed"}
    roles = load("splits.json")["files"]
    sites = {r["annotation"]: r["terms"] for r in load(f"keys/{split}.json")}
    by_file, origins = defaultdict(list), defaultdict(set)
    for origin in pool.origins:
        origins[origin.equation.split(":")[0]].add(origin.equation)
    for row in records:
        if row.view.task in TASKS:
            by_file[row.origin.equation.split(":")[0]].append(row)
    result = []
    for key, rows in sorted(by_file.items()):
        require(roles[key]["split"] == split, "Evidence from a different fold")
        result.extend(_file_cases(rows, load(f"graphs/{key}.json"), files[key], sites, origins[key]))
    require(len({r.key for r in result}) == len(result), "Duplicate question evidence")
    return result
