"""Detect large or whole-file test deletions without replacement tests or OpenSpec spec updates."""
import argparse
from fnmatch import fnmatch
import os
from pathlib import Path
import re
import subprocess
import sys


TEST_DIR_NAMES = frozenset({"test", "tests", "__tests__"})
TEST_FILE_PATTERNS = (
    "*test*.py",
    "*.test.js",
    "*.test.mjs",
    "*.test.cjs",
    "*.test.ts",
    "*.test.tsx",
    "*.test.jsx",
    "*.spec.js",
    "*.spec.mjs",
    "*.spec.cjs",
    "*.spec.ts",
    "*.spec.tsx",
    "*.spec.jsx",
    "*-browser.mjs",
)
OPENSPEC_MARKER = re.compile(
    r"^(?:##\s+(?:REMOVED|MODIFIED)\s+Requirements\b|(?:#{2,6}\s+|\*\*)?Scenario:\s*\S)",
    re.IGNORECASE,
)


def _git(*args):
    result = subprocess.run(
        ["git", *args],
        capture_output=True,
    )
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return result.stdout


def is_test_file(rel_path):
    path = Path(rel_path)
    parts = path.parts
    if not parts or parts[0] == "openspec":
        return False
    if any(part in TEST_DIR_NAMES for part in parts[:-1]):
        return True
    name = path.name.lower()
    return any(fnmatch(name, pattern) for pattern in TEST_FILE_PATTERNS)


def is_openspec_spec_file(rel_path):
    path = Path(rel_path)
    parts = path.parts
    if len(parts) < 3 or parts[0] != "openspec" or path.suffix.lower() != ".md":
        return False
    if parts[1] == "specs":
        return True
    return parts[1] == "changes" and len(parts) >= 5 and "specs" in parts[3:-1]


def _parse_numstat_z(raw):
    stats = {}
    for entry in os.fsdecode(raw).split("\0"):
        if not entry:
            continue
        parts = entry.split("\t", 2)
        if len(parts) != 3:
            continue
        added_raw, deleted_raw, rel_path = parts
        added = int(added_raw) if added_raw.isdigit() else 0
        deleted = int(deleted_raw) if deleted_raw.isdigit() else 0
        stats[rel_path] = (added, deleted)
    return stats


def _parse_name_status_z(raw):
    tokens = [t for t in os.fsdecode(raw).split("\0") if t]
    statuses = {}
    idx = 0
    while idx + 1 < len(tokens):
        status = tokens[idx]
        rel_path = tokens[idx + 1]
        statuses[rel_path] = status
        idx += 2
    return statuses


def _untracked_files():
    raw = _git("ls-files", "--others", "--exclude-standard", "-z")
    return [p for p in os.fsdecode(raw).split("\0") if p]


def _safe_read_lines(rel_path):
    path = Path(rel_path)
    if path.is_symlink() or not path.is_file():
        return []
    try:
        if path.resolve() != (Path.cwd() / path).resolve():
            return []
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _has_openspec_spec_update(merge_base, diff_paths, untracked_paths):
    spec_diff_paths = [p for p in diff_paths if is_openspec_spec_file(p)]
    if spec_diff_paths:
        raw_diff = _git("diff", "--no-renames", "-U0", merge_base, "--", *spec_diff_paths)
        text = raw_diff.decode("utf-8", errors="replace")
        for line in text.splitlines():
            if line.startswith("+++") or not line.startswith("+"):
                continue
            if OPENSPEC_MARKER.search(line[1:].strip()):
                return True

    for rel_path in untracked_paths:
        if not is_openspec_spec_file(rel_path):
            continue
        for line in _safe_read_lines(rel_path):
            if OPENSPEC_MARKER.search(line.strip()):
                return True

    return False


def check_test_deletions(base, min_deleted_lines, max_net_deleted_lines, min_replacement_ratio):
    merge_base = _git("merge-base", base, "HEAD").decode("utf-8", errors="replace").strip()
    numstat = _parse_numstat_z(_git("diff", "--no-renames", "--numstat", "-z", merge_base))
    statuses = _parse_name_status_z(_git("diff", "--no-renames", "--name-status", "-z", merge_base))
    untracked = [p for p in _untracked_files() if p not in numstat and p not in statuses]

    total_added = 0
    total_deleted = 0
    deleted_whole_files = []
    deleted_line_files = []
    has_replacement_test = False

    for rel_path in sorted(set(numstat) | set(statuses)):
        if not is_test_file(rel_path):
            continue
        added, deleted = numstat.get(rel_path, (0, 0))
        status = statuses.get(rel_path, "")
        total_added += added
        total_deleted += deleted
        if deleted > 0:
            deleted_line_files.append((rel_path, deleted, added))
        if status.startswith("D"):
            deleted_whole_files.append((rel_path, deleted))
        elif added > 0 or status.startswith("A"):
            has_replacement_test = True

    for rel_path in sorted(untracked):
        if not is_test_file(rel_path):
            continue
        added = len(_safe_read_lines(rel_path))
        total_added += added
        if added > 0:
            has_replacement_test = True

    has_spec_update = _has_openspec_spec_update(
        merge_base,
        sorted(set(numstat) | set(statuses)),
        untracked,
    )

    errors = []

    if deleted_whole_files and not has_replacement_test and not has_spec_update:
        details = ", ".join(f"{path} (-{deleted} lines)" for path, deleted in deleted_whole_files)
        errors.append(
            f"whole test file deletion without replacement tests or OpenSpec spec update: {details}"
        )

    net_deleted = total_deleted - total_added
    replacement_ratio = (total_added / total_deleted) if total_deleted > 0 else 1.0
    if (
        total_deleted >= min_deleted_lines
        and (net_deleted > max_net_deleted_lines or replacement_ratio < min_replacement_ratio)
        and not has_spec_update
    ):
        top_files = ", ".join(
            f"{path} (-{deleted}/+{added})"
            for path, deleted, added in sorted(deleted_line_files, key=lambda item: (-item[1], item[0]))
        )
        errors.append(
            f"large test deletion without sufficient replacement tests or OpenSpec spec update: "
            f"deleted {total_deleted} test lines, added {total_added} "
            f"(net -{net_deleted}, ratio {replacement_ratio:.2f}; "
            f"thresholds: min_deleted={min_deleted_lines}, max_net_deleted={max_net_deleted_lines}, "
            f"min_ratio={min_replacement_ratio:.2f}). "
            f"Affected test files: {top_files}"
        )

    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base",
        default=os.environ.get("OMB_DIFF_BASE", "origin/main"),
        help="base git ref to diff against (default: OMB_DIFF_BASE or origin/main)",
    )
    parser.add_argument(
        "--min-deleted-lines",
        type=int,
        default=100,
        help="minimum deleted test lines before enforcing replacement/spec checks (default: 100)",
    )
    parser.add_argument(
        "--max-net-deleted-lines",
        type=int,
        default=100,
        help="maximum net deleted test lines allowed without an OpenSpec spec update (default: 100)",
    )
    parser.add_argument(
        "--min-replacement-ratio",
        type=float,
        default=0.5,
        help="minimum ratio of added to deleted test lines required without an OpenSpec spec update (default: 0.5)",
    )
    args = parser.parse_args()
    try:
        errors = check_test_deletions(
            base=args.base,
            min_deleted_lines=args.min_deleted_lines,
            max_net_deleted_lines=args.max_net_deleted_lines,
            min_replacement_ratio=args.min_replacement_ratio,
        )
    except RuntimeError as exc:
        sys.exit(str(exc))
    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
