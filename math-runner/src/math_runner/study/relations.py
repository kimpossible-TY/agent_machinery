"""Optional, source-bound declarations for relations that syntax cannot establish."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
import re

from .files import digest
from .writing import _anchor

ROLES = ("purpose", "calculation", "justification", "interpretation", "motivation", "narration")
KINDS = (*ROLES, "assumption", "conclusion", "object", "mention")
ARGUMENT = ("step", "assumption", "conclusion")
BOUND = ("restates", "complements")


def declarations(spec, raw, events, starts, record):
    """Validate named nodes, edges and acyclicity before attachment to AST spans."""
    if spec is None:
        return {}, []
    if (not isinstance(spec, dict) or set(spec) != {"source_sha256", "lines", "items", "links"}
            or spec["source_sha256"] != record["source_sha256"]
            or digest(spec["lines"]) != digest(record["lines"])
            or not isinstance(spec["items"], list) or len(spec["items"]) > 256
            or not isinstance(spec["links"], list) or len(spec["links"]) > 512):
        raise ValueError("Bind a relations file with items and links to this source and range")
    nodes = [(kind, a, b) for kind, a, b, _ in events if kind in ("Text", "Equation")]
    items, mentions = {}, set()
    kinds = {s["id"]: "step" for s in record["steps"]}
    for item in spec["items"]:
        if (not isinstance(item, dict) or set(item) != {"id", "kind", "formula", "verbal"}
                or not isinstance(item["id"], str)
                or not re.fullmatch(r"[\w.-]{1,64}", item["id"])
                or item["id"] in kinds or item["kind"] not in KINDS):
            raise ValueError("Use a unique node id, kind and two evidence slots")
        name, kind = item["id"], item["kind"]
        f, v = item["formula"], item["verbal"]
        if (f is not None and v is not None or kind == "object" and f is None
                or kind in (*ROLES, "mention") and v is None):
            raise ValueError("Use one anchor per item. Only premises and conclusions may be absent")
        anchor = _anchor(raw, nodes, starts, "Text" if f is None else "Equation",
                         v if f is None else f)
        if kind=="mention":
            if any(start<anchor["end"] and anchor["start"]<end for start,end in mentions):
                raise ValueError("A mention needs one unambiguous declaration")
            mentions.add((anchor["start"],anchor["end"]))
        items[name] = {"kind":kind, "evidence":anchor, "in_formula":f is not None}
        kinds[name] = kind

    dependencies = TopologicalSorter()
    seen, bindings, purposes = set(), set(), set()
    for link in spec["links"]:
        if (not isinstance(link, list) or len(link) != 3 or not all(isinstance(k,str) for k in link)
                or link[0] not in kinds or link[2] not in kinds or link[0] == link[2]
                or tuple(link) in seen):
            raise ValueError("Use distinct links between known nodes")
        src, rel, dst = link
        a, b = kinds[src], kinds[dst]
        seen.add(tuple(link))
        if rel == "requires" and a in ("conclusion", "step") and b in ARGUMENT:
            dependencies.add(src, dst)
        elif rel == "refers_to" and a == "mention" and b == "object" and src not in bindings:
            bindings.add(src)
        elif (rel in BOUND and a in ROLES and b == "step" and (src, dst) not in purposes):
            if a=="narration" and rel!="restates":
                raise ValueError("Bind a narrated computation to the step it restates")
            purposes.add((src, dst))
        else:
            raise ValueError("Incompatible or contradictory relation")
    try:
        dependencies.prepare()
    except CycleError as exc:
        raise ValueError("Dependencies must form a directed acyclic graph") from exc
    return items, spec["links"]
