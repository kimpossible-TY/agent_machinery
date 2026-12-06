"""Validate repository paths and list reader sources or changed files."""
from pathlib import Path
import os
import posixpath
import subprocess


REPO_ROOT = Path.cwd().resolve()


def verify_repo_path(rel_path, repo_root=None):
    """Allow ordinary files and clean, tracked links to tracked internal targets."""
    root = REPO_ROOT if repo_root is None else Path(repo_root).resolve()
    name = os.fspath(rel_path)

    def refuse():
        raise ValueError(f"refusing symlink: {name}")

    def safe_relative(value):
        parts = value.split("/")
        return (bool(value) and not posixpath.isabs(value)
                and not any(c in value for c in "\0\n\r\\")
                and not any(part in {".", ".."} or part.lower() == ".git" for part in parts))

    if not safe_relative(name):
        refuse()
    path = Path(name)
    full = root / path

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    def head_entry(relative):
        entries = git("ls-tree", "-z", "HEAD", "--", ":(literal)" + relative).split(b"\0")
        for entry in entries:
            if entry:
                info, entry_name = entry.split(b"\t", 1)
                if os.fsdecode(entry_name) == relative:
                    return info.split()
        return None

    def internal_target(candidate):
        target = candidate.resolve(strict=True)
        relative = target.relative_to(root)
        if target == root or any(part.lower() == ".git" for part in relative.parts):
            refuse()
        return target

    def has_symlink_component(relative):
        current = root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return True
        return False

    validated = {}
    visiting = set()

    def validate_components(relative):
        parts = relative.split("/")
        for index in range(len(parts)):
            sym_rel = "/".join(parts[:index + 1])
            sym_path = root / sym_rel
            if not sym_path.is_symlink():
                continue
            if sym_rel in visiting:
                refuse()
            if sym_rel not in validated:
                visiting.add(sym_rel)
                entry = head_entry(sym_rel)
                staged = git("ls-files", "--stage", "-z", "--", ":(literal)" + sym_rel).split(b"\0")
                staged = [row.split(b"\t", 1) for row in staged if row]
                if (entry is None or entry[0] != b"120000" or len(staged) != 1
                        or staged[0][0].split() != [b"120000", entry[2], b"0"]
                        or os.fsdecode(staged[0][1]) != sym_rel):
                    refuse()
                raw_target = os.readlink(sym_path)
                if os.fsencode(raw_target) != git("cat-file", "blob", entry[2].decode("ascii")):
                    refuse()
                if (not raw_target or posixpath.isabs(raw_target)
                        or any(c in raw_target for c in "\0\n\r\\")):
                    refuse()
                joined = posixpath.normpath(posixpath.join(posixpath.dirname(sym_rel), raw_target))
                if not safe_relative(joined) or head_entry(joined) is None:
                    refuse()
                target = internal_target(sym_path)
                if target != internal_target(root / joined):
                    refuse()
                validate_components(joined)
                visiting.remove(sym_rel)
                validated[sym_rel] = joined
            # Continue through the physical target so nested links use their Git paths.
            remainder = parts[index + 1:]
            if remainder:
                validate_components("/".join([validated[sym_rel], *remainder]))
            return

    try:
        # Most scan entries need no Git queries at all, including deleted files.
        if full.resolve() == full and not has_symlink_component(path):
            return path
        validate_components(path.as_posix())
        internal_target(full)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError):
        refuse()
    return path


def _paths(args, prefixes):
    output = subprocess.check_output(["git", *args, "-z", "--", *prefixes], cwd=REPO_ROOT)
    return set(os.fsdecode(output).split("\0")) - {""}


def _verified_files(names):
    for name in sorted(names):
        path = verify_repo_path(name)
        if (REPO_ROOT / path).is_file():
            yield path


def git_ls_files(*prefixes):
    yield from _verified_files(_paths(["ls-files", "-co", "--exclude-standard"], prefixes))


def changed_files(base, *prefixes):
    merge_base = subprocess.check_output(["git", "merge-base", base, "HEAD"],
                                        cwd=REPO_ROOT, text=True).strip()
    names = _paths(["diff", "--no-renames", "--name-only", merge_base], prefixes)
    names.update(_paths(["ls-files", "--others", "--exclude-standard"], prefixes))
    yield from _verified_files(names)
