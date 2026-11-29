"""Audit checked OpenSpec tasks and their implementation, test and commit references."""
import argparse
from functools import lru_cache
from pathlib import Path
import re
import subprocess
import sys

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


def audit(task):
    if not local_file(str(task)):
        raise ValueError(f"invalid task file {task}")
    fence = None
    for number, line in enumerate(task.read_text().splitlines(), 1):
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if marker:
            chars, rest = marker.groups()
            if fence is None:
                fence = chars
            elif chars.startswith(fence) and not rest.strip():
                fence = None
        if fence or not re.match(r"^\s*-\s+\[[xX]\]\s+", line):
            continue
        evidence = EVIDENCE.search(line)
        if evidence:
            file, test, symbol, commit = evidence.groups()
            if local_file(file) and local_file(test) and test_exists(test, symbol) and ancestor(commit):
                continue
        yield f"{task}:{number}: missing or invalid evidence: {line.strip()[:90]}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tasks", nargs="*", type=Path)
    args = parser.parse_args()
    tasks = args.tasks or sorted(Path("openspec/changes").rglob("tasks.md"))
    errors = [error for task in tasks for error in audit(task)]
    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
