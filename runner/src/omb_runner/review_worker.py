"""Bounded snapshot analysis in a separate, offline process; no SQLite access."""
import json
import os
import subprocess
import sys
from hashlib import sha256
from io import BytesIO
from pathlib import Path

if not __package__:
    # Launched via python -I from the trusted runner, never from the candidate.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from omb_runner import review_graph as graph
from omb_runner import repo_profile, review_shadow, review_tokens
from omb_runner.integrations import REVIEW_DIFF_METADATA_OPTIONS, REVIEW_DIFF_OPTIONS, review_git_command, review_patch_env
from omb_runner.catalog_schema import escape_id_text as escape
from omb_runner.harness_capture import digest, revision

MAX_FILES = 400
MAX_BYTES = 16 * 1024 * 1024


class Snapshot:
    def __init__(self, root):
        self.argv = review_git_command(root)
        self.env = review_patch_env(repo_profile.clean_git_env())

    def git(self, *args, data=None):
        cmd = [*self.argv, *args]
        if data is not None:
            # Only cat-file --batch with a pre-checked total object size.
            return subprocess.check_output(cmd, input=data, stderr=subprocess.DEVNULL, env=self.env)
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=self.env) as proc:
            result = proc.stdout.read(MAX_BYTES + 1)
            if len(result) > MAX_BYTES:
                proc.kill()
                raise ValueError("git_output_limit")
            if proc.wait():
                raise ValueError("git_read_failed")
            return result

    def ancestor(self, old, new):
        if not revision(old) or not revision(new):
            raise ValueError("invalid_revision")
        code = subprocess.run([*self.argv, "merge-base", "--is-ancestor", old, new],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False, env=self.env).returncode
        if code not in (0, 1):
            raise ValueError("missing_ancestry")
        return code == 0

    def tree(self, commit):
        blobs = {}
        for entry in self.git("ls-tree", "-rlz", commit).split(b"\0"):
            if entry:
                info, path = entry.split(b"\t", 1)
                _, kind, oid, length = info.split()
                if kind == b"blob":
                    blobs[os.fsdecode(path)] = (oid, int(length))
        if len(blobs) > 100_000:
            raise ValueError("tree_limit")
        return blobs

    def sources(self, tree, names):
        objects = {
            p: oid for p, (oid, length) in tree.items()
            if length <= graph.MAX_BLOB and (p.endswith("Cargo.toml") or
                                             p in names and graph.ext(p) in graph.TEXT_EXT)
        }
        if sum(tree[p][1] for p in objects) > MAX_BYTES or len(objects) > 4096:
            raise ValueError("source_limit")
        keys = sorted(set(objects.values()))
        if not keys:
            return {}
        stream = BytesIO(self.git("cat-file", "--batch", data=b"\n".join(keys) + b"\n"))
        text = {}
        for oid in keys:
            key, kind, length = stream.readline().split()
            blob = stream.read(int(length))
            if key != oid or kind != b"blob" or stream.read(1) != b"\n":
                raise ValueError("missing_blob")
            if b"\0" not in blob[:8000]:
                text[key] = blob.decode("utf-8", "replace")
        return {p: text.get(oid, "") for p, oid in objects.items()}

    def diff(self, base, target, *options, diff_options=REVIEW_DIFF_OPTIONS):
        return self.git("diff", *diff_options, *options, base, target, "--")

    def changes(self, base, target):
        result = {}
        raw = self.diff(
            base, target, "--raw", "-z", "--no-abbrev", "--no-renames", diff_options=REVIEW_DIFF_METADATA_OPTIONS,
        )
        fields = iter(raw.split(b"\0"))
        for header in fields:
            if not header:
                break
            _, _, old, new, code = header.decode("ascii").split()
            path = os.fsdecode(next(fields))
            result[path] = {
                "change": code, "old_oid": old if old.strip("0") else None,
                "new_oid": new if new.strip("0") else None, "rename_peer": None,
            }
        if len(result) > MAX_FILES:
            raise ValueError("file_limit")
        if {"A", "D"} <= {v["change"] for v in result.values()}:
            renamed = self.diff(
                base, target, "--name-status", "-z", "--find-renames", "-l400", "--diff-filter=R",
                diff_options=REVIEW_DIFF_METADATA_OPTIONS,
            )
            items = iter(renamed.split(b"\0"))
            for code in items:
                if code:
                    before, after = os.fsdecode(next(items)), os.fsdecode(next(items))
                    result[before]["rename_peer"] = escape(after)
                    result[after]["rename_peer"] = escape(before)
        return result

    def costs(self, base, target, names, encoder, context):
        # Both invocations use Git's same path order and disable rename pairing.
        patch = self.diff(base, target, "--no-renames", "--full-index", f"-U{context}")
        chunks = (b"\n" + patch).split(b"\ndiff --git ")
        if chunks[0] not in (b"", b"\n") or len(chunks) != len(names) + 1:
            raise ValueError("patch_boundaries")
        result = {}
        for path, chunk in zip(names, chunks[1:], strict=True):
            raw = b"diff --git " + chunk
            if len(result) + 1 < len(names):
                raw += b"\n"
            result[path] = len(encoder.encode_ordinary(raw.decode("utf-8", "replace")))
        return result


def collect(request):
    repo = Snapshot(request["root"])
    base, head, target = (request[k] for k in ("base", "head", "candidate"))
    if not revision(target) or not repo.ancestor(base, head):
        raise ValueError("invalid_lineage")
    if request["merge"]:
        parents = repo.git("rev-list", "--parents", "-1", target).decode().split()
        if (parents != [target, base, head] or
                repo.git("rev-parse", f"{target}^{{tree}}") != repo.git("rev-parse", f"{head}^{{tree}}")):
            raise ValueError("invalid_merge_lineage")
    elif head != target:
        raise ValueError("invalid_head")
    tree = repo.tree(target)
    result = {"tree": sorted(escape(p) for p in tree)}
    if request.get("resume"):
        return result
    if request["fingerprint"] != sha256(b"").hexdigest():
        return {**result, "error": "dirty_checkout"}
    options = ("--binary", "--full-index") if request.get("merge_diff", request["merge"]) else ("--full-index",)
    if sha256(repo.diff(base, target, *options)).hexdigest() != request["diff_sha256"]:
        return {**result, "error": "snapshot_mismatch"}
    current = repo.changes(base, target)
    if sorted(map(escape, current)) != sorted(request["paths"]):
        return {**result, "error": "manifest_mismatch"}
    previous_id, previous = None, None
    for round_id, old in request["prior"]:
        if old == head:
            continue
        try:
            related = repo.ancestor(old, head)
        except ValueError:
            # Missing Git objects cannot establish a safe predecessor. Keep
            # the current snapshot as a new full-scope baseline.
            break
        if related:
            previous_id, previous = round_id, old
            break
    delta = repo.changes(previous, target) if previous else {}
    files = {}
    for path in sorted(current.keys() | delta.keys()):
        change = current.get(path, {})
        step = delta.get(path, {})
        files[escape(path)] = {
            "kind": graph.category(path), "mandatory": previous is None or path in delta,
            "cumulative": path in current, "change": change.get("change"),
            "rename_peer": change.get("rename_peer"), "delta_change": step.get("change"),
            "delta_rename_peer": step.get("rename_peer"), "base_oid": change.get("old_oid", step.get("new_oid")),
            "previous_oid": step.get("old_oid", change.get("new_oid") if previous else None),
            "candidate_oid": change.get("new_oid", step.get("new_oid")),
            "patch_tokens": None, "delta_tokens": None,
        }
    result.update(previous_id=previous_id, files=files, matched=True)
    try:
        encoder = review_tokens.encoding(request["cache"])
    except ImportError:
        return {**result, "error": "tokenizer_unavailable"}
    except OSError:
        return {**result, "error": "tokenizer_cache_unavailable"}
    except ValueError:
        return {**result, "error": "tokenizer_version_or_hash"}
    try:
        cumulative = repo.costs(base, target, current, encoder, 3)
        incremental = repo.costs(previous, target, delta, encoder, 0) if previous else {}
        for path in current.keys() | delta.keys():
            f = files[escape(path)]
            f["patch_tokens"] = cumulative.get(path)
            f["delta_tokens"] = incremental.get(path, 0) if previous else None
    except (OSError, ValueError, RuntimeError, OverflowError, subprocess.SubprocessError):
        return {**result, "error": "tokenization_failed"}
    if request["finder_shadow"] and previous:
        try:
            nodes = sorted(current)
            sources = repo.sources(tree, current)
            commits = graph.history(repo.git(*graph.HISTORY_ARGS, base))
            edges = graph.build_graph(nodes, tree, sources, commits)
            walk = review_shadow.ppr(nodes, edges, delta)
            result["graph_sha256"] = digest([nodes, [(a, b, w) for (a, b), w in edges.items()]])
            result["walk"] = {escape(p): w for p, w in walk.items()}
        except (OSError, ValueError, RuntimeError, ArithmeticError, subprocess.SubprocessError):
            return {**result, "error": "graph_failed"}
    return result


if __name__ == "__main__":
    try:
        output = collect(json.load(sys.stdin))
    except (OSError, ValueError, RuntimeError, LookupError, StopIteration, subprocess.SubprocessError):
        # No Git errors, paths, or provider diagnostics in the public log.
        output = {"error": "snapshot_analysis_failed"}
    json.dump(output, sys.stdout, allow_nan=False, separators=(",", ":"))
