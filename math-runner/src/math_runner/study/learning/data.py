"""Rebuild only whitelisted relations from v0.10. Do not pass the evidence graph to the learner."""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass

from ..corpus.syntax import local_file
from ..corpus.verify import require
from ..files import decode, digest
from .examples import Hole, MASK, Origin, Pool, Record, View, word

HIDDEN = {"callout", "annotation", "footnote", "brace_caption", "ink_spec", "label", "reference", "placement"}
MAX_DISPLAY = 512
SEED = 20261223


def _start(n):
    return n["span"]["start"]


def _end(n):
    return n["span"]["end"]


def _inside(n, owner):
    return _start(owner) <= _start(n) and _end(n) <= _end(owner)


@dataclass(frozen=True)
class Clean:
    tokens: tuple
    rows: tuple
    align: tuple
    expressions: tuple
    # The following field is only for projecting recorded spans onto the stripped sequence.
    bounds: tuple
    trees: tuple

    def indices(self, node):
        return [i for i, (a, b) in enumerate(self.bounds) if _start(node) <= a and b <= _end(node)]


def strip(parts, bodies):
    """Keep only the actual math argument of each wrapper, even for nested marks."""
    hidden = [item for item in parts if item["kind"] in HIDDEN]
    wrappers = [(n, bodies.get(n["id"])) for n in parts if n["kind"] in {"mark", "strike", "brace"}]

    def visible_math(n):
        if any(_inside(n, h) for h in hidden):
            return False
        # A math-mode tag or stroke can itself contain symbol or operator nodes. An
        # unbound wrapper contributes no tokens rather than exposing its attributes.
        return all(body is not None and _inside(n, body) for call, body in wrappers if _inside(n, call))

    visible = sorted((n for n in parts if n["kind"] in ("symbol", "operator", "alignment")
                      and n["origin"] == "syntax" and visible_math(n)), key=_start)
    tokens = [n for n in visible if n["kind"] != "alignment"]
    if not tokens or len(tokens) > MAX_DISPLAY:
        return None
    row_starts = sorted(_start(r) for r in parts if r["kind"] == "row")
    points = [_start(n) for n in visible if n["kind"] == "alignment"]
    bounds = tuple((_start(n), _end(n)) for n in tokens)
    starts = [_start(n) for n in tokens]
    row_ids, alignment, rows = {}, [], []
    for a, _ in bounds:
        i = max(0, bisect_left(row_starts, a+1)-1)
        rows.append(row_ids.setdefault(i, len(row_ids)))
        alignment.append(bisect_left(points, a)-bisect_left(points, row_starts[i] if row_starts else 0))
    expressions, trees = set(), set()
    for part in parts:
        if part["kind"] != "expression" or part["origin"] != "syntax":
            continue
        i, j = bisect_left(starts, _start(part)), bisect_left(starts, _end(part))
        if j-i >= 2 and _end(tokens[j-1]) <= _end(part):
            expressions.add((i, j))
            trees.add((i, j, part["syntax_kind"]))
    return Clean(tuple(n["span"]["sha256"] for n in tokens), tuple(rows), tuple(alignment),
                 tuple(sorted(expressions)), bounds, tuple(sorted(trees)))


def subtree(seq, a, b, symbols):
    """Ordered induced syntax tree, with leaf classes. No spelling, position, or node ID."""
    shape = []
    for i in range(a, b):
        for u, v, kind in sorted(seq.trees, key=lambda t: (-t[1], t[2])):
            if u == i and v <= b:
                shape.append(word("open."+kind))
        shape.append(word("leaf.symbol" if seq.bounds[i] in symbols else "leaf.operator"))
        shape.extend(word("close") for u, v, _ in seq.trees if a <= u and v == i+1)
    return tuple(shape)


def _holes(pool, origin, seq, parts):
    symbols = {(_start(n), _end(n)) for n in parts if n["kind"] == "symbol"}
    locations = [(i, i+1) for i, p in enumerate(seq.bounds) if p in symbols]
    chunks = [(i, j) for i, j in seq.expressions if 2 <= j-i <= 6]
    for task, sites in (("symbol", locations), ("subgraph", chunks)):
        # The sampled location depends on counts, not the identity of the hidden token(s).
        sites = [(a, b) for a, b in sites if len(seq.tokens)-(b-a) >= 2]
        if not sites:
            pool.skip(task, "no_suitable_site")
            continue
        index = int(digest([SEED, task, len(sites), len(seq.tokens)])[:8], 16) % len(sites)
        a, b = sites[index]
        query = seq.tokens[max(0, a-6):a] + (MASK,) + seq.tokens[b:b+6]
        target = seq.tokens[a:b] if task == "symbol" else subtree(seq, a, b, symbols)
        pool.holes.append(Hole(task, query, target, origin, origin.equation))


def _ranges(pool, origin, seq, operations, nodes):
    for kind, task in (("cancellation", "cancel"), ("group", "brace")):
        ops = [op for op in operations if op["kind"] == kind and op["status"] == "specified"]
        if not ops:
            continue
        # BIO covers all instances of one kind. No gold-dependent option windows or count.
        view = View(task, seq.tokens, rows=seq.rows, align=seq.align, expressions=seq.expressions)
        bio = [0]*len(seq.tokens)
        for op in ops:
            ix = seq.indices(nodes[op["inputs"][0]])
            if (not ix or ix != list(range(ix[0], ix[-1]+1)) or any(bio[i] for i in ix)):
                pool.skip(task, "empty_or_overlapping_scopes")
                break
            bio[ix[0]:ix[-1]+1] = [1] + [2]*(len(ix)-1)
        else:
            pool.records.append(Record(view, tuple(bio), origin, origin.equation))


def _colors(pool, origin, seq, links, nodes):
    # Each option must have an observed style. Absence of a style is never a negative.
    values = []
    for term, color in links:
        indices = seq.indices(nodes[term])
        if not indices:
            pool.omitted["color", "empty_colored_site"] += len(links)
            return
        values.append((tuple(seq.tokens[j] for j in indices), term, color))
    if len(values) < 3 or len(values) > 128:
        if values:
            pool.omitted["color", "need_two_other_styled_terms"] += len(links)
        return
    for i, (query, key, style) in enumerate(values):
        other = values[:i]+values[i+1:]
        options = tuple(item[0] for item in other)
        labels = tuple(int(item[2] == style) for item in other)
        if len(set(options)) != len(options):
            pool.skip("color", "indistinguishable_terms")
            continue
        pool.records.append(Record(View("color", query, options), labels, origin, key))


def _annotations(pool, entries, origins, nodes, parts):
    for x, y in entries:
        eq = y["equation"]
        if eq not in origins:
            pool.skip("annotation", "no_clean_display")
            continue
        require(set(x) == {"options", "query"}, "Unexpected field in masked inputs")
        # Construct the entire graph input before inspecting a target slot or any position.
        view = View("annotation", tuple(map(word, x["query"])),
                    tuple(tuple(map(word, option)) for option in x["options"]))
        note = nodes[y["annotation"]]
        terms = [nodes[t] for t in y["terms"]]
        rows = [r for r in parts[eq] if r["kind"] == "row"]
        tokens = sorted(_start(n) for n in parts[eq] if n["kind"] in ("operator", "symbol"))
        def gap(t):
            a, b = sorted((t, note), key=_start)
            return max(0, bisect_left(tokens, _start(b))-bisect_left(tokens, _end(a)))
        # These source-order controls are explicitly privileged and never enter the model.
        controls = (("source_nearest", tuple(-gap(t) for t in terms)),
                    ("source_same_row", tuple(int(any(_inside(t, r) and _inside(note, r) for r in rows))
                                              for t in terms)))
        pool.records.append(Record(view, (y["target_slot"],), origins[eq], y["annotation"], controls))


def _inline_context(parts, nodes, bodies):
    """A small context from ordinary inline math only. No code, captions or nested equations."""
    hidden = [n for n in nodes.values() if n["kind"] in HIDDEN or n["kind"] in {"mark", "strike", "brace"}]
    result = defaultdict(list)
    for eq in (n for n in nodes.values() if n["kind"] == "equation"):
        if (eq["display"] or eq["parent_equation"] or eq["in_definition"] or
                any(_inside(eq, h) for h in hidden)):
            continue
        seq = strip(parts[eq["id"]], bodies)
        if seq:
            result[eq["paragraph"]].append((_start(eq), _end(eq), seq.tokens))
    return {k: sorted(v) for k, v in result.items()}


def _references(pool, refs, origins, clean, nodes, follows, inline):
    # Propose the last four distinct, labeled, preceding displays in this file.
    # Keep limited inline math near the reference, with a single masked link, and
    # the beginning of the next display. Never expose label spellings or node IDs.
    order = sorted(origins, key=lambda eq: _start(nodes[eq]))
    prior = set(follows.values()) & set(order)
    for ref in refs:
        site = nodes[ref["node"]]
        if ref["status"] != "specified" or ref["cross_split"]:
            pool.skip("reference", "unresolved_or_other_split")
            continue
        if ref["target"] not in follows or follows[ref["target"]] not in prior:
            pool.skip("reference", "no_local_display_link")
            continue
        before = [q for q in reversed(order) if q in prior and _end(nodes[q]) <= _start(site)]
        after = next((q for q in order if _start(nodes[q]) >= _end(site)), None)
        if not after or len(before) < 2:
            pool.skip("reference", "no_context_or_pool")
            continue
        choices = before[:4]
        options = tuple(clean[q].tokens for q in choices)
        if len(set(options)) != len(options):
            pool.skip("reference", "repeated_options")
            continue
        nearby = inline.get(site["paragraph"], ())
        left = [t for _, end, ts in nearby if end <= _start(site) for t in ts]
        right = [t for start, _, ts in nearby if _end(site) <= start for t in ts]
        query = (*left[-6:], MASK, *right[:6], *clean[after].tokens[:16])
        view = View("reference", query, options)
        target = follows[ref["target"]]
        if target not in choices:
            pool.skip("reference", "outside_previous_four")
            continue
        controls = (("previous_display", tuple(-i for i in range(len(options)))),)
        pool.records.append(Record(view, (choices.index(target),), origins[after], ref["node"], controls))


def extract(pool, graph, units, role, entries, refs):
    nodes = {n["id"]: n for n in graph["nodes"]}
    parts, by_eq, colored = defaultdict(list), defaultdict(list), defaultdict(list)
    for node in nodes.values():
        if node["equation"]:
            parts[node["equation"]].append(node)
    for op in graph["operations"]:
        by_eq[op["equation"]].append(op)
    edges = graph["edges"]
    styles = {e["to"]: nodes[e["from"]]["span"]["sha256"] for e in edges
              if e["kind"] == "styles" and e["status"] == "specified"}
    bodies = {e["from"]: nodes[e["to"]] for e in edges if e["kind"] == "marks" and e["status"] == "specified"}
    follows = {e["from"]: e["to"] for e in edges if e["kind"] == "follows_equation"}
    for e in edges:
        if e["kind"] == "marks" and e["from"] in styles:
            term = e["to"]
            colored[nodes[term]["equation"]].append((term, styles[e["from"]]))
    clean, origins = {}, {}
    for u in units:
        eq = u["equation"]
        seq = strip(parts[eq], bodies)
        if seq is None:
            for name in ("symbol", "subgraph"):
                pool.skip(name, "no_tokens_or_too_long")
            for kind, name in (("cancellation", "cancel"), ("group", "brace")):
                if any(op["kind"] == kind for op in by_eq[eq]):
                    pool.skip(name, "no_tokens_or_too_long")
            if colored[eq]:
                pool.omitted["color", "no_tokens_or_too_long"] += len(colored[eq])
            continue
        origin = Origin(role["collection"], role["topic"], role["group"], eq, u["duplicate_group"],
                        digest(seq.tokens))
        clean[eq], origins[eq] = seq, origin
        pool.origins.append(origin)
        _holes(pool, origin, seq, parts[eq])
        _ranges(pool, origin, seq, by_eq[eq], nodes)
        _colors(pool, origin, seq, colored[eq], nodes)
    _annotations(pool, entries, origins, nodes, parts)
    if refs:
        _references(pool, refs, origins, clean, nodes, follows, _inline_context(parts, nodes, bodies))


def fold(directory, fingerprint, name):
    """Only load graph files belonging to the requested fold after corpus verification."""
    require(name in {"train", "validation", "test"}, "Unknown graph fold")
    index = decode(local_file(directory, "index.json"))
    require(fingerprint == index["fingerprint"] == digest({k: v for k, v in index.items()
                                                          if k != "fingerprint"}), "Stale data index")
    def load(file):
        data = local_file(directory, file, 128 << 20)
        require(digest(data) == index["artifacts"][file], "Graph study artifact changed")
        return decode(data)
    split = load("splits.json")
    roles = {k: v for k, v in split["files"].items() if v["split"] == name}
    units, entries, refs = defaultdict(list), defaultdict(list), defaultdict(list)
    for u in split["units"]:
        if u["split"] == name:
            require(u["file"] in roles and not u["skip"], "Split ownership mismatch")
            units[u["file"]].append(u)
    for x, y in zip(load(f"masked/{name}.json"), load(f"keys/{name}.json"), strict=True):
        owner = y["equation"].split(":")[0]
        require(owner in roles, "Invalid masked example owner")
        entries[owner].append((x, y))
    for r in load("references.json"):
        if r["kind"] == "reference" and r["node"].split(":")[0] in roles:
            refs[r["node"].split(":")[0]].append(r)
    pool = Pool()
    for fid, role in roles.items():
        require(name == "test" or role["collection"] != "pde3", "PDE 3 must remain held out")
        graph = load(f"graphs/{fid}.json")
        extract(pool, graph, units[fid], role, entries[fid], refs[fid])
    return pool
