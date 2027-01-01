"""Read-only cohort inventory. No raw findings or source text written to disk."""

import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "runner/src"))
from omb_runner import integrations
STATE = Path(os.getenv("OMB_STUDY_STATE", ROOT / "runner/state")).resolve()
GATE = STATE / "github-merge-gate"
LG = Path(os.getenv("LAGRANGIAN_REPO", ROOT.parent / "lagrangian"))
REPOS = {
    "lg": LG,
    "pr14": Path(os.getenv("OMB_STUDY_OBJECTS", GATE / "deliver/objects/9ade0d11a35c83c0.git")),
}
LIMITS = {"lg": 7450, "pr14": 108}


def git(repo, *args, check=True, data=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        [*integrations.review_git_command(REPOS[repo]), *args],
        capture_output=True,
        input=data,
        check=check,
        timeout=60,
        env=dict(integrations.review_patch_env(env), GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
                 GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0"),
    )


def diff(repo, base, head, *flags):
    options = (integrations.REVIEW_DIFF_METADATA_OPTIONS if any(
        flag in flags for flag in ("--raw", "--name-only", "--name-status", "--numstat"))
        else integrations.REVIEW_DIFF_OPTIONS)
    return git(
        repo, "diff", *options, *flags, base, head, "--"
    ).stdout


@lru_cache(None)
def ancestor(repo, old, new):
    p = git(repo, "merge-base", "--is-ancestor", old, new, check=False)
    if p.returncode not in (0, 1):
        raise ValueError((old, new, p.stderr[:150]))
    return p.returncode == 0


@lru_cache(None)
def lineage(repo, sha):
    if repo == "lg":
        return sha
    parents = git(repo, "log", "-1", "--format=%P", sha).stdout.decode().split()
    assert len(parents) == 2
    return parents[1]


@lru_cache(None)
def paths(repo, base, head):
    return tuple(
        p.decode()
        for p in diff(repo, base, head, "--name-only", "-z", "--no-renames").split(
            b"\0"
        )
        if p
    )


INDEX = re.compile(
    rb"^index ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})(?= |\n)", re.MULTILINE
)


def patch_match(full, patch):
    if full == patch:
        return True
    # Git shortens object IDs depending on repository size at the time.
    # Compare *every* recorded byte, including both object ID prefixes.
    widths = iter((len(m[1]), len(m[2])) for m in INDEX.finditer(patch))

    def shorten(m):
        n, k = next(widths, (40, 40))
        return b"index " + m[1][:n] + b".." + m[2][:k]

    return INDEX.sub(shorten, full) == patch


@dataclass
class Review:
    repo: str
    base: str
    head: str
    id: int
    started: int
    finished: int
    synth: dict
    finders: dict
    matched: str
    run: str

    @property
    def group(self):
        return self.repo + "-" + self.base[:10]

    @property
    def files(self):
        return paths(self.repo, self.base, self.head)


def rows(repo):
    state = STATE if repo == "lg" else GATE
    db = sqlite3.connect((state / "runner.sqlite3").as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only = ON")
    result = db.execute(
        """
        SELECT a.id, a.run_id, a.step_name, a.started_at, a.finished_at, a.result_json, a.model,
               COALESCE(json_extract(r.context_json,'$.review_base_sha'),r.base_sha) base,
               coalesce(r.canonical_repo_root,r.repo_root) loc
        FROM step_attempts a JOIN runs r USING(run_id)
        WHERE a.id <= ? AND a.step_name LIKE 'verify:code-reviewer:%'
          AND a.status='ok' AND a.finished_at IS NOT NULL ORDER BY a.id""",
        (LIMITS[repo],),
    ).fetchall()
    db.close()
    for r in result:
        if repo == "lg":
            if not (
                r["loc"].endswith("/lagrangian")
                or "/lg-2026" in r["loc"]
                or "/lagrangian/fix-sourcemap-timeout-" in r["loc"]
            ):
                continue
        elif "deliver-pr-14-" not in r["run_id"]:
            continue
        p = json.loads(r["result_json"] or "null")
        if not isinstance(p, dict) or p.get("verdict") not in {"pass", "fail"}:
            continue
        p["model"] = r["model"]
        yield r, p


def reviews(repo, counts):
    state = STATE if repo == "lg" else GATE
    pending = defaultdict(dict)
    for r, payload in rows(repo):
        role = r["step_name"].split(":")[-1]
        b, h = r["base"], payload.get("checked_sha")
        if b and h and h.startswith(b + ".."):
            h = h[42:]
        if not all(re.fullmatch("[0-9a-f]{40}", sha or "") for sha in (b, h)):
            counts["missing_sha_" + role] += 1
            continue
        key = (r["run_id"], b, h)
        if role != "synth":
            pending[key][role] = (r["started_at"], payload)
            continue
        counts["synth"] += 1
        fs = pending.pop(key, {})
        if b == h:
            counts["head_is_base"] += 1
            continue
        try:
            names = paths(repo, b, h)
        except subprocess.CalledProcessError:
            counts["unavailable"] += 1
            continue
        if not names or len(names) > 400:
            counts["outside_size"] += 1
            continue
        if not ancestor(repo, b, h):
            counts["outside_ancestry"] += 1
            continue
        assert Path(r["run_id"]).name == r["run_id"]
        logs = state / "runs" / r["run_id"] / "logs"
        patches = [
            p.read_bytes()
            for p in logs.glob("code-review-diff*.patch")
            if p.is_file() and not p.is_symlink()
        ]
        full = diff(repo, b, h, "--full-index")
        matches = (
            "no_patch"
            if not patches
            else ("match" if any(patch_match(full, p) for p in patches) else "mismatch")
        )
        counts[matches] += 1
        counts["with_two_finders"] += len(fs) == 2
        yield Review(
            repo,
            b,
            h,
            r["id"],
            min([r["started_at"]] + [a for a, _ in fs.values()]),
            r["finished_at"],
            payload,
            {k: p for k, (_, p) in fs.items()},
            matches,
            r["run_id"],
        )


def previous(history, curr):
    # Exclude overlapping runs; walk back through the actual branch, not ID-adjacent siblings.
    return next(
        (
            p
            for p in reversed(history)
            if p.finished <= curr.started
            and p.head != curr.head
            and ancestor(
                curr.repo, lineage(curr.repo, p.head), lineage(curr.repo, curr.head)
            )
        ),
        None,
    )


def groups(all_reviews):
    data = defaultdict(list)
    for r in all_reviews:
        data[r.group].append(r)
    for g, rs in sorted(data.items()):
        yield g, sorted(rs, key=lambda r: (r.finished, r.id))


def chains(rs):
    linked = {}
    history = []
    for r in rs:
        if r.head in linked:
            continue
        p = previous(history, r)
        parents = linked[p.head] if p else []
        linked[r.head] = [*parents, r]
        history.append(r)
        yield parents, r


def inventory():
    for repo in REPOS:
        counts = Counter()
        rows_ = list(reviews(repo, counts))
        print(repo, dict(counts), flush=True)
        for setting in ["all", "match"]:
            q = Counter()
            large = []
            for g, rs in groups(
                [r for r in rows_ if setting == "all" or r.matched == setting]
            ):
                pairs = [(ps, r) for ps, r in chains(rs) if ps and len(r.files) >= 8]
                q["same_head_extra"] += len(rs) - len({r.head for r in rs})
                q["groups"] += bool(pairs)
                q["pairs"] += len(pairs)
                q["published"] += sum(len(r.synth["findings"]) for _, r in pairs)
                if pairs:
                    large.append(
                        (
                            g,
                            len(pairs),
                            max(len(r.files) for _, r in pairs),
                            sum(len(r.synth["findings"]) for _, r in pairs),
                        )
                    )
            print(setting, q, sorted(large, key=lambda x: -x[1])[:25], flush=True)


if __name__ == "__main__":
    inventory()
