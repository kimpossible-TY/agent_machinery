"""Build local, path-free historical replay data from verified snapshots."""

import json
import re
import sys
from collections import Counter, defaultdict
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath as PP

from sources import HERE, REPOS, ROOT, chains, diff, git, groups, paths, reviews

sys.path.insert(0, str(ROOT / "runner/src"))
from omb_runner import review_graph as graph
from omb_runner import review_tokens

CACHE = HERE / ".cache"
SEVERITY = re.compile(r"^\W*(BLOCKER|SHOULD_FIX|SHOULD-FIX|NIT)\b", re.IGNORECASE)
URGENT = {"BLOCKER", "SHOULD_FIX"}
PATH = re.compile(
    r"((?:/?[\w.@+-]+/)*[\w.@+-]+\.[A-Za-z0-9]{1,12})(?=$|[^A-Za-z0-9_.-]|\.(?:\s|$))"
)
HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


@lru_cache(1)
def encoder():
    return review_tokens.encoding(review_tokens.cache_path())


@lru_cache(32768)
def tokens(data):
    return len(encoder().encode_ordinary(data.decode("utf-8", "replace")))


def pieces(repo, base, head, zero=False):
    names = paths(repo, base, head)
    data = diff(
        repo, base, head, "--no-renames", "--full-index", "-U0" if zero else "-U3"
    )
    chunks = re.split(rb"(?m)(?=^diff --git )", data)
    assert not chunks[0] and len(chunks) == len(names) + 1
    for p, c in zip(names, chunks[1:]):
        assert p.encode() in c.split(b"\n", 1)[0], p
        yield p, c


class Snapshot:
    def __init__(self, repo):
        self.repo = repo
        self.blobs = {}
        self.histories = {}

    def history(self, base):
        if base not in self.histories:
            self.histories[base] = list(
                graph.history(git(self.repo, *graph.HISTORY_ARGS, base).stdout)
            )
        return self.histories[base]

    def load(self, head, names):
        self.head = head
        self.tree_map = {}
        for row in git(self.repo, "ls-tree", "-r", "-z", head).stdout.split(b"\0"):
            if row:
                meta, p = row.split(b"\t", 1)
                _, kind, oid = meta.split()
                if kind == b"blob":
                    self.tree_map[p.decode()] = oid
        want = set(names) | {p for p in self.tree_map if p.endswith("Cargo.toml")}
        missing = sorted(
            {self.tree_map[p] for p in want if p in self.tree_map} - self.blobs.keys()
        )
        if missing:
            proc = git(
                self.repo, "cat-file", "--batch", data=b"\n".join(missing) + b"\n"
            )
            data = BytesIO(proc.stdout)
            for oid in missing:
                key, typ, length = data.readline().split()
                assert key == oid and typ == b"blob"
                raw = data.read(int(length))
                assert data.read(1) == b"\n"
                self.blobs[key] = b"" if b"\0" in raw[:8000] else raw
        return frozenset(self.tree_map)

    def raw(self, p):
        return self.blobs[self.tree_map[p]] if p in self.tree_map else b""

    def blob(self, rev, path):
        assert rev == self.head
        data = self.raw(path)
        return "" if len(data) > graph.MAX_BLOB else data.decode("utf-8", "replace")


def citations(r, tree):
    index = defaultdict(list)
    for p in tree | set(r.files):
        index[PP(p).name].append(p)

    def resolve(text):
        seen = {}
        for m in PATH.finditer(text):
            raw = m[1].removeprefix("./")
            choices = index.get(PP(raw).name, ())
            exact = [c for c in choices if c == raw or raw.endswith("/" + c)]
            suffix = [c for c in choices if c.endswith("/" + raw)]
            if exact:
                p = max(exact, key=len)
            elif len(suffix) == 1:
                p = suffix[0]
            else:
                continue
            line = re.match(r"(?:`?[:#]L?)(\d+)", text[m.end() :])
            seen.setdefault(p, int(line[1]) if line else 0)
        return seen

    def parse(report):
        for text in dict.fromkeys(report["findings"]):
            m = SEVERITY.match(text)
            yield (m[1].replace("-", "_").upper() if m else "UNKNOWN", resolve(text))

    evidence = Counter()
    finder = {}
    for k, f in r.finders.items():
        evidence.update(resolve(" ".join(map(str, f.get("evidence", [])))).keys())
        finder[k] = {next(iter(ps)) for s, ps in parse(f) if s in URGENT and ps}
    return list(parse(r.synth)), evidence, finder


def locations(parsed):
    return Counter(next(iter(ps)) for s, ps in parsed if s in URGENT and ps)


def hunk_distance(chunk, line):
    if not line:
        return None
    return min(
        (
            max(0, int(a) - line, line - int(a) - max(1, int(b or 1)) + 1)
            for a, b in HUNK.findall(chunk)
        ),
        default=None,
    )


def transition(snap, ps, r, refs, changes):
    names = r.files
    idx = {p: i for i, p in enumerate(names)}
    tree = snap.load(r.head, names)
    sources = {
        p: snap.blob(r.head, p)
        for p in set(names) | {p for p in tree if p.endswith("Cargo.toml")}
    }
    links = graph.build_graph(names, tree, sources, snap.history(r.base))
    patches = dict(pieces(r.repo, r.base, r.head))
    delta = dict(pieces(r.repo, ps[-1].head, r.head, True))
    before = [locations(refs[a.id][0]) for a in reversed(ps)]
    all_paths = [
        {p for s, paths_ in refs[a.id][0] if s in URGENT for p in paths_}
        for a in reversed(ps)
    ]
    ds = [set(delta), *(changes[a.id] for a in reversed(ps[1:]))]
    directory = {}
    files = []
    for p in names:
        age = evidence = 0
        for a, changed in zip(reversed(ps), ds):
            if p in changed or p not in a.files:
                break
            age += 1
            evidence += int(refs[a.id][1][p] > 0)
        files.append(
            {
                "cost": tokens(patches[p]),
                "source": tokens(snap.raw(p)),
                "kind": graph.category(p),
                "directory": directory.setdefault(str(PP(p).parent), len(directory)),
                "delta": tokens(delta.get(p, b"")),
                "age": age,
                "evidence": evidence,
                "recent": sum(0.5**k for k, d in enumerate(ds) if p in d),
                "previous": p in all_paths[0],
                "prior": sum(a[p] for a in before),
                "hot": sum(0.65**k * a[p] for k, a in enumerate(before)),
                "cited": sum(0.65**k for k, a in enumerate(all_paths) if p in a),
            }
        )
    targets = []
    for sev, ps_ in refs[r.id][0]:
        first = next(iter(ps_), None)
        targets.append(
            {
                "severity": sev,
                "anchor": idx.get(first),
                "resolved": bool(ps_),
                "cited": [idx[p] for p in ps_ if p in idx],
                "external": len(set(ps_) - idx.keys()),
                "line": ps_.get(first, 0),
                "distance": hunk_distance(delta.get(first, b""), ps_.get(first, 0)),
            }
        )
    finder = refs[r.id][2]
    return {
        "group": r.group,
        "id": r.id,
        "prior_id": ps[-1].id,
        "depth": len(ps),
        "same_run": r.run == ps[-1].run,
        "head": r.head[:12],
        "delta_out": sum(tokens(v) for p, v in delta.items() if p not in idx),
        "files": files,
        "targets": targets,
        "finder": {k: sorted(idx[p] for p in v if p in idx) for k, v in finder.items()},
        "edges": sorted(
            (idx[a], idx[b], w) for (a, b), w in links.items() if w >= graph.TAU
        ),
    }


def extract():
    CACHE.mkdir(exist_ok=True)
    repeats, data, inventory = [], [], {}
    for repo in REPOS:
        counts = Counter()
        rows = [r for r in reviews(repo, counts) if r.matched == "match"]
        inventory[repo] = counts
        snap = Snapshot(repo)
        for g, rs in groups(rows):
            copies = defaultdict(list)
            for r in rs:
                copies[r.head].append(r)
            pairs = [(ps, r) for ps, r in chains(rs) if ps and len(r.files) >= 8]
            if not pairs and not any(len(v) > 1 for v in copies.values()):
                continue
            refs, changes = {}, {}
            for r in rs:
                refs[r.id] = citations(r, snap.load(r.head, r.files))
            for series in copies.values():
                if len(series) > 1:
                    prior = set()
                    for k, r in enumerate(series):
                        sites = set(locations(refs[r.id][0])) & set(r.files)
                        repeats.append(
                            {
                                "group": g,
                                "head": r.head[:12],
                                "k": k,
                                "n": len(r.files),
                                "sites": len(sites),
                                "new": len(sites - prior),
                                "same_models": {
                                    key: p["model"] for key, p in r.finders.items()
                                }
                                == {
                                    key: p["model"]
                                    for key, p in series[0].finders.items()
                                },
                            }
                        )
                        prior.update(sites)
            for ps, r in chains(rs):
                if ps:
                    changes[r.id] = set(paths(repo, ps[-1].head, r.head))
            for ps, r in pairs:
                data.append(transition(snap, ps, r, refs, changes))
            print(g, len(pairs), flush=True)
    for name, obj in [("replay", data), ("repeats", repeats), ("inventory", inventory)]:
        out = CACHE / (name + ".json")
        out.write_text(json.dumps(obj, sort_keys=True, separators=(",", ":")))
        print(name, len(obj), sha256(out.read_bytes()).hexdigest())


if __name__ == "__main__":
    extract()
