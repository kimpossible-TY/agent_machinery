"""One reversible edit in native Typst. No project code is evaluated here."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
import stat
import string

from ..study.active import local
from ..study.corpus.syntax import Tree
from ..study.corpus.verify import require
from ..study.files import digest
from ..typst_scope import infer_repo_root, resolve_scope
from .storage import read_regular

MISSING = "UNCREATED"
# A scalar like phi_n'' or x^2 is indivisible. In particular, x^2 is not x x.
LETTER = r"(?:[a-zA-Zα-ωΑ-Ω]|alpha|beta|gamma|delta|epsilon|theta|kappa|lambda|mu|nu|xi|pi|rho|sigma|tau|phi|psi|omega)"
ATOM = rf"(?:{LETTER}(?:_[a-zA-Z0-9])?(?:'{{1,3}}|\^[1-9])?|[1-9][0-9]{{0,3}})"
TOKEN = re.compile(ATOM)
FAMILY = re.compile(r"[a-z][a-z0-9-]{1,63}")
OPS = ("bridge", "recall", "cue")


def canonical(path):
    p = Path(path).expanduser().absolute()
    require(not p.is_symlink() and p.suffix == ".typ", "Use a regular .typ file")
    return p.parent.resolve(strict=True) / p.name


def snapshot(path, *, dir_fd=None):
    if dir_fd is None:
        require(canonical(path) == path, "Source route changed")
    try:
        raw, st = read_regular(path if dir_fd is None else path.name, 1 << 20,
                               dir_fd=dir_fd, unshared=True)
    except FileNotFoundError:
        return MISSING, None, None
    require(raw and not re.search(br"\r(?!\n)", raw), "Use nonempty UTF-8 with LF or CRLF")
    return digest(raw), raw, stat.S_IMODE(st.st_mode)


def binding(target, draft, repo, scope_args):
    target = canonical(target)
    root = infer_repo_root(target, repo)
    require(target.is_relative_to(root), "Target must be inside the project")
    base, raw, mode = snapshot(target)
    require((base == MISSING) == (draft is not None), "Supply --draft only for a new target")
    require(scope_args["document_flag"] is True, "Document verification is required")
    if draft is not None:
        require(not scope_args["lines_arg"] and not scope_args["subsection_id"],
                "Creating a new manuscript requires whole-file scope")
        draft = canonical(draft)
        _, raw, _ = snapshot(draft)
        require(raw is not None, "Missing baseline draft")
    scope = resolve_scope(draft or target, **scope_args)
    return {"target": str(target), "repo": str(root), "draft": str(draft) if draft else None,
            "base": base, "mode": mode, "original": digest(raw), "scope_args": scope_args,
            "scope": scope.to_dict()}, raw, scope


def _product(value):
    text = value.strip()
    negative = text.startswith(("-", "−"))
    terms = text[int(negative):].split()
    require(1 <= len(terms) <= 8 and all(TOKEN.fullmatch(atom) for atom in terms),
            "unsupported_scalar_product")
    return negative, terms


def _locate(tree, line):
    indices = [i for i, n in enumerate(tree.nodes) if n.kind == "Equation" and n.display
               and tree.loc(i)["line"] == line]
    require(len(indices) == 1, "Expected exactly one display on the specified line")
    i = indices[0]
    loc = tree.loc(i)
    require(loc["end_line"] == line and tree.nodes[tree.parents[i]].kind == "Markup",
            "Use a single-line display in manuscript text")
    before = tree.raw[tree.lines[line - 1]:loc["start"]]
    require(not before.strip(), "Start the display on its own line")
    index = tree.parents[i]
    while index is not None:
        require(tree.nodes[index].kind not in {"Raw", "LetBinding", "Closure", "Conditional",
                "WhileLoop", "ForLoop", "SetRule", "ShowRule", "CodeBlock"},
                "Use literal prose outside a computed or reusable definition")
        index = tree.parents[index]
    text = tree.text(i)
    body = text[1:-1].strip()
    require(text.startswith("$") and text.endswith("$") and body.count("=") == 1
            and len(body) <= 120, "Expected one short, complete scalar equality")
    left, right = body.split("=")
    _product(left)
    _product(right)
    return {"span": loc, "text": text, "body": body, "parent": tree.parents[i]}


def _bridge(fact, goal):
    # Reuse the v0.17 sign and multiplicity check via a bijective atom table.
    a, b = map(_product, fact.split("="))
    c, d = map(_product, goal.split("="))
    atom_list = list(dict.fromkeys(t for _, terms in (a, b, c, d) for t in terms))
    encode = dict(zip(atom_list, string.ascii_letters))
    decode = {v: k for k, v in encode.items()}

    def expr(pair):
        neg, terms = pair
        return ("−" if neg else "") + " ".join(encode[t] for t in terms)

    def expand(value):
        neg = value.startswith("−")
        return ("-" if neg else "") + " ".join(decode[t] for t in value[int(neg):].split())

    _, witness = local.bridge(expr(a) + " = " + expr(b), expr(c) + " = " + expr(d))
    middle = expand(witness["middle"])
    q = witness["factor"]
    factor = q.replace("−", "-") if q in ("1", "−1") else expand(q)
    # A unit multiplication by itself must not rephrase an identical side.
    sign, terms = _product(middle)
    require(all((sign, Counter(terms)) != (s, Counter(ts)) for s, ts in (c, d)), "redundant_bridge")
    require(len(middle) + len(goal) <= 140, "bridge_too_long")
    return middle, {"rule": "multiply_both_sides", "premise": fact, "factor": factor,
                    "middle": middle, "conclusion": goal, "condition": "commuting scalars in one context"}


def _mark(text, symbol):
    require(isinstance(symbol, str) and TOKEN.fullmatch(symbol) and not symbol.isdigit(),
            "supply_a_specific_symbol")
    # The entire (possibly signed) product has already been parsed.
    parts = list(re.finditer(r"[^ \t=$−-]+", text))
    hits = [m for m in parts if m[0] == symbol]
    require(len(hits) == 1, "missing_or_ambiguous_correspondence")
    m = hits[0]
    return text[:m.start()] + "underline(" + symbol + ")" + text[m.end():]


def _proposal(kind, spec, premise, at):
    a, b = premise["body"], at["body"]
    if kind == "bridge":
        require(spec["scalar"] is True, "scalar_assumption_unconfirmed")
        middle, proof = _bridge(a, b)
        changed = at["text"].replace("=", "= " + middle + " =", 1)
        return [(at, changed)], proof
    if kind == "recall":
        require(spec["at"] - spec["premise"] >= 3, "adjacent_premise")
        require("".join(a.split()) != "".join(b.split()), "already_visible")
        # An inline side condition keeps the original prose attached to its
        # conclusion and preserves the number and position of display labels.
        require(len(a) + len(b) <= 95, "recall_too_long")
        changed = at["text"][:-1].rstrip() + " quad (" + a + ") $"
        return [(at, changed)], {
            "rule": "repeat_literal_beside_equation", "premise": a, "conclusion": b}
    require(kind == "cue", "Unknown operation")
    symbol = spec["symbol"]
    return [(p, _mark(p["text"], symbol)) for p in (premise, at)], {
        "rule": "paired_underline", "symbol": symbol, "condition": "same object in both displays"}


def _inside(scope, line):
    if scope.lines and not scope.lines[0] <= line <= scope.lines[1]:
        return False
    return scope.mode == "section" or any(sub.subsection_id in scope.subsection_ids and
           sub.line_start <= line <= sub.line_end for sub in scope.all_subsections)


def _references(tree):
    return [(n.kind, tree.text(i)) for i, n in enumerate(tree.nodes)
            if n.kind in {"Label", "Ref", "Heading", "ModuleImport", "ModuleInclude"}]


def _apply(tree, syntax, scope, edits, witness):
    raw = rebuilt = tree.raw
    replacements = []
    for obj, new in reversed(edits):
        span = obj["span"]
        require(_inside(scope, span["line"]), "outside_approved_scope")
        start, end = span["start"], span["end"]
        require(raw[start:end] == obj["text"].encode() and "\n" not in new, "inconsistent_display")
        rebuilt = rebuilt[:start] + new.encode() + rebuilt[end:]
        replacements.append({"span": span, "before": obj["text"], "after": new})
    restored = rebuilt
    for edit in reversed(replacements):
        start = edit["span"]["start"]
        after = edit["after"].encode()
        require(restored[start:start+len(after)] == after, "wrong_replacement_span")
        restored = restored[:start] + edit["before"].encode() + restored[start + len(after):]
    require(restored == raw and raw != rebuilt, "nonreversible_edit")
    check = Tree(rebuilt, syntax)
    require(not check.issues() and check.stamp == tree.stamp, "invalid_typst")
    require(_references(check) == _references(tree), "reference_or_heading_change")
    require(sum(n.display is True for n in check.nodes) == sum(n.display is True for n in tree.nodes),
            "equation_numbering_risk")
    return rebuilt, {"edits": list(reversed(replacements)), "witness": witness,
                     "roundtrip_sha256": digest(restored)}


def generate(raw, syntax, scope, spec):
    require(set(spec) == {"family", "premise", "at", "scalar", "symbol"}
            and isinstance(spec["family"], str) and FAMILY.fullmatch(spec["family"])
            and type(spec["scalar"]) is bool
            and (spec["symbol"] is None or (isinstance(spec["symbol"], str)
                 and TOKEN.fullmatch(spec["symbol"]) and not spec["symbol"].isdigit()))
            and type(spec["premise"]) is int and type(spec["at"]) is int
            and 1 <= spec["premise"] < spec["at"], "Specify an earlier premise and a later use")
    tree = Tree(raw, syntax)
    require(not tree.issues(), "Resolve Typst syntax errors before proposing edits")
    a, b = (_locate(tree, spec[k]) for k in ("premise", "at"))
    require(a["parent"] == b["parent"], "Use equations in the same markup context")
    require(_inside(scope, spec["at"]), "Conclusion outside the requested scope")
    cards = {"original": (raw, None)}
    omissions = {}
    for op in OPS:
        try:
            edits, proof = _proposal(op, spec, a, b)
            cards[op] = _apply(tree, syntax, scope, edits, proof)
        except ValueError as exc:
            omissions[op] = str(exc)
    dossier = {"parser": tree.stamp, "premise": a, "at": b, "omitted": omissions,
               "needs_project": any(n.kind in {"ModuleImport", "ModuleInclude"} or
                                    (n.kind == "Ident" and tree.text(i) in {"eval", "plugin"})
                                    for i, n in enumerate(tree.nodes)),
               "references": digest(_references(tree))}
    return dossier, cards
