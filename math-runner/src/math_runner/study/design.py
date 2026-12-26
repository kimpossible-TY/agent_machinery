"""Three-factor study design. Vertex 0 is the common center, not a preferred style."""
from __future__ import annotations

import random

AXES = ("symbolic_density", "problem_latency", "physical_intuition")
PAIR_ITEMS = (
    "Which passage relies more on mathematical notation to convey its reasoning? "
    "Consider what the prose leaves implicit. Do not count symbols alone.",
    "Which passage introduces the main mathematical task LATER in the exposition? "
    "Look for the governing question or problem statement, in words or equations.",
    "Which passage gives more physical interpretation of the mathematical objects or mechanism?",
)
PROBES = (
    "Does the passage specify the primary mathematical objects using formulas?",
    "Does a formula carry a step of the reasoning?",
    "Would removing the equations make it difficult to reconstruct the key argument?",
    "Are relations between the formulas expressed mainly through notation?",
    "Does the exposition write out an intermediate calculation symbolically?",
    "Is notation the main vehicle for explaining the argument?",
)
PAIR_OPTIONS = {
    "a": "A exhibits more of the requested trait.", "b": "B exhibits more of the requested trait.",
    "tie": "Both exhibit it to the same degree.", "unclear": "Insufficient evidence to compare.",
}
PROBE_OPTIONS = {"yes": "Supported.", "no": "Not supported.", "unclear": "Insufficient evidence."}


def features(point):
    x, y, z = point
    return (x, y, z, x*x, y*y, z*z, x*y, x*z, y*z)


def rank(rows):
    """Eliminate the small design matrix. Inputs are differences of coded levels."""
    a = [list(row) for row in rows]
    r = 0
    for col in range(len(a[0]) if a else 0):
        pivot = next((i for i in range(r, len(a)) if abs(a[i][col]) > 1e-9), None)
        if pivot is None:
            continue
        a[r], a[pivot] = a[pivot], a[r]
        for i in range(r+1, len(a)):
            scale = a[i][col] / a[r][col]
            a[i] = [x-scale*y for x, y in zip(a[i], a[r])]
        r += 1
    return r


def design(slot=0, seed=20261223):
    if type(slot) is not int or not 0 <= slot < 10000:
        raise ValueError("Use a topic slot from 0 to 9999")
    points, edges, reader = [[0, 0, 0]], [], []
    for i, j in ((0, 1), (0, 2), (1, 2)):
        start = len(points)
        for k, (x, y) in enumerate(((1, 1), (-1, 1), (-1, -1), (1, -1))):
            z = [0, 0, 0]
            z[i], z[j] = x, y
            points.append(z)
            edges.extend([[0, start+k], [start+k, start+(k+1) % 4]])
        reader.extend([len(edges)-8+2*(slot % 4), len(edges)-7+2*((slot+1) % 4)])
    rng = random.Random(seed + slot)
    rng.shuffle(reader)
    rows = [[x-y for x, y in zip(features(points[i]), features(points[j]))] for i, j in edges]
    return {
        "axes": list(AXES), "points": points, "pairs": edges, "seed": seed, "slot": slot,
        "reader_pairs": [edges[e][::rng.choice((-1, 1))] for e in reader],
        "quadratic_rank": rank(rows), "rim_rank": rank(rows[1::2]),
        "cycle_dimension": len(edges)-len(points)+1,
    }


def schedule(passages, *, seed, repeats):
    """Create matched, blinded packets. Only data and questions go to the linter."""
    if not 1 <= repeats <= 10:
        raise ValueError("Choose 1 to 10 repetitions")
    size = len(passages)
    if size not in (2, 13) or any(
        not isinstance(s, str) or not s.strip() or len(s.encode()) > 6000 for s in passages
    ):
        raise ValueError("Use 2 or 13 nonempty passages of at most 6000 bytes each")
    if len({s.strip() for s in passages}) != size:
        raise ValueError("Passages must be distinct")
    rng = random.Random(seed)
    pairs = design()["pairs"] if size == 13 else [[0, 1]]
    order = list(range(len(pairs)))
    rng.shuffle(order)
    first = [rng.randrange(2) for _ in pairs]
    packets = []
    for repeat in range(repeats):
        for direction in range(2):
            for offset in range(0, len(pairs), 6):
                data, items, labels = {}, [], []
                for e in order[offset:offset+6]:
                    name = f"pair_{len(data)}"
                    side = first[e] ^ direction
                    i, j = pairs[e]
                    a, b = (j, i) if side else (i, j)
                    data[name] = {"A": passages[a], "B": passages[b]}
                    for axis, prompt in zip(AXES, PAIR_ITEMS):
                        items.append(["trait", f"Only compare {name}. {prompt} Ignore overall quality.",
                                      PAIR_OPTIONS])
                        labels.append({"edge": e, "axis": axis, "a": a, "b": b, "repeat": repeat})
                packets.append((data, items, labels))
    if size == 13:
        order = list(range(size))
        rng.shuffle(order)
        for group in (order[:7], order[7:]):
            data, items, labels = {}, [], []
            for i in group:
                name = f"passage_{len(data)}"
                data[name] = passages[i]
                for number, prompt in enumerate(PROBES, 1):
                    items.append(["probe", f"Only examine {name}. {prompt}", PROBE_OPTIONS])
                    labels.append({"vertex": i, "probe": number})
            packets.append((data, items, labels))
    return packets
