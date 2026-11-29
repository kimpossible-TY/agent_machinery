"""List changed files across committed, staged, unstaged and untracked changes."""
from pathlib import Path
import os
import subprocess


def changed_files(base, *prefixes):
    merge_base = subprocess.check_output(["git", "merge-base", base, "HEAD"], text=True).strip()
    def paths(args):
        output = subprocess.check_output(["git", *args, "-z", "--", *prefixes])
        return set(os.fsdecode(output).split("\0")) - {""}
    names = paths(["diff", "--no-renames", "--name-only", merge_base])
    names.update(paths(["ls-files", "--others", "--exclude-standard"]))
    for name in sorted(names):
        path = Path(name)
        if path.resolve() != Path.cwd() / path:
            raise ValueError(f"refusing symlink: {name}")
        if path.is_file():
            yield path
