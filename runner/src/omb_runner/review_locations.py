"""Resolve existing string findings locally without storing a second copy of the prose."""
import re
from collections import defaultdict
from hashlib import sha256
from pathlib import PurePosixPath

SEVERITY = re.compile(r"^\W*(BLOCKER|SHOULD_FIX|SHOULD-FIX|NIT)\b", re.IGNORECASE)
# Require a token boundary on the left to avoid rescanning long unbroken inputs.
PATH = re.compile(
    r"`([^`\n]{1,4096}\.[A-Za-z0-9]{1,12})(?=`|[:#]L?[0-9]{1,9}(?:-[0-9]+)?`)|"
    r"(?<![\w.@+\\/-])([\w.@+\\/-]+\.[A-Za-z0-9]{1,12})(?=$|[^A-Za-z0-9_.-]|\.(?:\s|$))"
)
LINE = re.compile(r"`?[:#]L?([0-9]{1,9})(?![0-9])")


class Resolver:
    def __init__(self, manifest, tree):
        self.complete = tree is not None
        self.by_name = defaultdict(set)
        for path in set(manifest).union(tree or ()):
            self.by_name[PurePosixPath(path).name].add(path)

    def resolve(self, raw):
        value = raw.removeprefix("./")
        choices = self.by_name.get(PurePosixPath(value).name, ())
        if value in choices:
            return value, "exact", None
        if not self.complete:
            return None, None, "tree_unavailable"
        if raw.startswith("/"):
            matches = [p for p in choices if raw.endswith("/" + p)]
            if matches:
                return max(matches, key=len), "absolute_suffix", None
        matches = [p for p in choices if p.endswith("/" + value)]
        if len(matches) == 1:
            return matches[0], "suffix" if "/" in value else "basename", None
        return None, None, "ambiguous" if matches else "not_in_tree"

    def parse(self, text):
        label = SEVERITY.match(text)
        severity = label[1].upper().replace("-", "_") if label else "UNKNOWN"
        paths = set()
        locations = []
        for match in PATH.finditer(text):
            if len(locations) >= 1024:
                raise ValueError("finding_location_limit")
            path, confidence, error = self.resolve(match[1] or match[2])
            line = LINE.match(text, match.end())
            number = int(line[1]) if line else None
            primary = path is not None and not paths
            locations.append((path, number or None, primary, confidence, error))
            if path is not None:
                paths.add(path)
        reason = None if paths else (locations[0][-1] if locations else "no_path")
        return severity, reason, locations

    def observations(self, items):
        seen = {}
        remaining = 2 * 1024 * 1024
        sites_left = 4096
        for ordinal, text in enumerate(items):
            if not isinstance(text, str):
                raise TypeError("invalid_finding")
            raw = text.encode("utf-8", "surrogatepass")
            remaining -= len(raw)
            if remaining < 0 or ordinal >= 4096:
                raise ValueError("finding_limit")
            fingerprint = sha256(raw).hexdigest()
            duplicate = seen.get(fingerprint)
            seen.setdefault(fingerprint, ordinal)
            severity, reason, sites = self.parse(text)
            sites_left -= len(sites)
            if sites_left < 0:
                raise ValueError("attempt_location_limit")
            yield ordinal, fingerprint, duplicate, severity, reason, sites
