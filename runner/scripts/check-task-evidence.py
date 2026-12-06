"""Audit checked OpenSpec tasks and their implementation, test and commit references."""
import argparse
from collections import Counter
import os
from functools import lru_cache
from pathlib import Path
import re
import subprocess
import sys

from reader_paths import changed_files

EVIDENCE = re.compile(r"<!-- evidence: file=(\S+) test=(\S+)#([^#\s]+) commit=([a-f0-9]{7,40}) -->\s*$")


def local_file(name):
    path = Path(name)
    return (not path.is_absolute() and ".." not in path.parts and ".git" not in path.parts
            and path.resolve() == Path.cwd() / path and path.is_file())


@lru_cache(maxsize=None)
def ancestor(sha):
    return subprocess.run(["git", "merge-base", "--is-ancestor", sha, "HEAD"],
                          stderr=subprocess.DEVNULL).returncode == 0


@lru_cache(maxsize=None)
def test_exists(file, name):
    return bool(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", Path(file).read_text()))


def non_fenced_lines(contents):
    fence = None
    for number, line in enumerate(contents.splitlines(), 1):
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if marker:
            chars, rest = marker.groups()
            if fence is None:
                fence = chars
                continue
            if chars.startswith(fence) and not rest.strip():
                fence = None
                continue
        if fence is None:
            yield number, line


def checked_lines(contents):
    for number, line in non_fenced_lines(contents):
        if re.match(r"^\s*-\s+\[[xX]\]\s+", line):
            yield number, line


def unchecked_lines(contents):
    for number, line in non_fenced_lines(contents):
        if re.match(r"^\s*-\s+\[\s\](?:\s+|$)", line):
            yield number, line


def task_key(line):
    text = line.split("<!-- evidence:", 1)[0].strip()
    number = re.match(r"^-\s+\[[xX]\]\s+(\d+(?:\.\d+)+)\b", text)
    return number.group(1) if number else text


def audit(task, previous="", fail_on_unchecked=False):
    if not local_file(str(task)):
        raise ValueError(f"invalid task file {task}")
    contents = task.read_text()
    already_checked = Counter(task_key(line) for _, line in checked_lines(previous))
    for number, line in checked_lines(contents):
        key = task_key(line)
        if already_checked[key]:
            already_checked[key] -= 1
            continue
        evidence = EVIDENCE.search(line)
        if evidence:
            file, test, symbol, commit = evidence.groups()
            if local_file(file) and local_file(test) and test_exists(test, symbol) and ancestor(commit):
                continue
        yield f"{task}:{number}: missing or invalid evidence: {line.strip()[:90]}"
    if fail_on_unchecked:
        unchecked = list(unchecked_lines(contents))
        if unchecked:
            noun = "task remains" if len(unchecked) == 1 else "tasks remain"
            yield f"{task}: {len(unchecked)} unchecked {noun}"
            for number, line in unchecked:
                yield f"{task}:{number}: unchecked task: {line.strip()[:90]}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tasks", nargs="*", type=Path)
    parser.add_argument("--all", action="store_true", help="audit existing checked tasks too")
    parser.add_argument("--base", default=os.environ.get("OMB_DIFF_BASE", "origin/main"))
    parser.add_argument(
        "--fail-on-unchecked",
        action="store_true",
        help="fail when audited tasks.md files still contain unchecked tasks",
    )
    args = parser.parse_args()
    if args.all:
        tasks = args.tasks or sorted(Path("openspec/changes").glob("*/**/tasks.md"))
        errors = [
            error
            for task in tasks
            for error in audit(task, fail_on_unchecked=args.fail_on_unchecked)
        ]
    else:
        base = subprocess.check_output(["git", "merge-base", args.base, "HEAD"], text=True).strip()
        errors = []
        for task in changed_files(base, "openspec/changes"):
            if task.name != "tasks.md" or len(task.parts) < 4 or (args.tasks and task not in args.tasks):
                continue
            previous = ""
            if subprocess.check_output(["git", "ls-tree", base, "--", str(task)]):
                previous = subprocess.check_output(["git", "show", f"{base}:{task}"], text=True)
            errors.extend(audit(task, previous, fail_on_unchecked=args.fail_on_unchecked))
    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
