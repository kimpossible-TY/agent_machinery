"""Read-only file references and search candidates for an EGM review at one Git commit."""
from collections import defaultdict
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
from tempfile import NamedTemporaryFile
import time
from urllib.parse import unquote

from .repo_profile import clean_git_env
from .egm_semantic import prioritize

LINK = re.compile(r'\[[^\]\n]*\]\(<?([^\s>)]+)>?(?:\s+[^)]+)?\)|#?link\("([^"\n]+)"\)')
INLINE_CODE = re.compile(r'`([^`\n]+)`')
FILE_EXTENSIONS = (
    "c", "cc", "cpp", "css", "go", "h", "html", "java", "js", "jsx", "json", "kt", "mjs",
    "php", "py", "rb", "rs", "sh", "sql", "svelte", "swift", "toml", "ts", "tsx", "typ", "vue", "yaml", "yml",
)
FILE_REFERENCE = re.compile(
    r"(?:[\w./-]*/[\w./-]*|[\w.-]+\.(?:md|" + "|".join(FILE_EXTENSIONS) + r"))"
)
FILE_SUFFIXES = {"." + ext for ext in FILE_EXTENSIONS}
GREP_LINE = re.compile(rb'([^\0]+)\0(\d+)\0([^\n]*)\n')
SEARCH_IDENTIFIER = re.compile(
    r"[a-zA-Z][a-zA-Z0-9]*[_-][a-zA-Z0-9_-]+|[a-z]+[A-Z][a-zA-Z0-9]+"
)


def _is_test(path: str) -> bool:
    parts = PurePosixPath(path).parts
    name = parts[-1]
    return (
        any(part in {"test", "tests", "__tests__", "spec", "specs", "e2e"} for part in parts[:-1])
        or name.startswith("test_")
        or name.rsplit(".", 1)[0].endswith(("_test", ".test", ".spec"))
    )


class RevisionSearch:
    def __init__(self, repo: Path, revision: str):
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", revision):
            raise ValueError("expected a Git commit SHA or hexadecimal abbreviation")
        self.repo = repo
        self.deadline: float | None = None
        self.repo = Path(self._git("rev-parse", "--show-toplevel").decode().rstrip("\n"))
        self.revision = self._git("rev-parse", "--verify", revision + "^{commit}").decode().strip()
        self.files = set()
        for entry in self._git("ls-tree", "-rz", "--full-tree", self.revision).split(b"\0"):
            mode, _, path = entry.partition(b"\t")
            if mode.startswith((b"100644 blob ", b"100755 blob ")):
                self.files.add(path.decode("utf-8", "surrogateescape"))

    def _git(self, *args: str, no_matches_ok: bool = False) -> bytes:
        timeout = 30.0 if self.deadline is None else min(30.0, self.deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("EGM search budget exhausted")
        try:
            result = subprocess.run(
                ["git", "-C", str(self.repo), *args], env=clean_git_env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            if self.deadline is not None:
                raise TimeoutError("EGM search budget exhausted") from exc
            raise ValueError(f"Git {args[0]} exceeded 30 seconds") from exc
        if result.returncode and not (no_matches_ok and result.returncode == 1):
            raise ValueError(result.stderr.decode(errors="replace").strip() or "Git query failed")
        return result.stdout

    def document_lines(self, document: str) -> list[str]:
        if document not in self.files:
            raise ValueError(f"document is not a tracked regular file at {self.revision}: {document}")
        return self._git("cat-file", "blob", f"{self.revision}:{document}").decode(errors="replace").splitlines()

    def references(self, documents: list[str]) -> dict:
        tracked = set(self.files)
        for path in self.files:
            tracked.update(str(parent) for parent in PurePosixPath(path).parents if parent.parts)

        # Index quoted suffixes once, including directory paths inferred from tracked files.
        by_suffix = defaultdict(list)
        for path in sorted(tracked):
            parts = path.split("/")
            for start in range(len(parts)):
                by_suffix["/".join(parts[start:])].append(path)

        references = []
        for document in documents:
            for number, line in enumerate(self.document_lines(document), 1):
                links = (match.group(1) or match.group(2) for match in LINK.finditer(line))
                quoted = (ref for ref in INLINE_CODE.findall(line) if FILE_REFERENCE.fullmatch(ref))
                for ref in dict.fromkeys([*links, *quoted]):
                    path = unquote(ref.split("#", 1)[0])
                    candidates = []
                    if not path:
                        continue
                    if re.match(r"^[\w+.-]+:", path) or path.startswith("//"):
                        status = "external"
                    elif path.startswith("/"):
                        status = "route_or_absolute"
                    else:
                        relative = posixpath.normpath(posixpath.join(posixpath.dirname(document), path))
                        root = posixpath.normpath(path)
                        if relative in tracked:
                            candidates = [relative]
                        elif root in tracked:
                            candidates = [root]
                        elif not path.startswith(("./", "../")):
                            candidates = by_suffix.get(root, [])
                        status = {0: "unresolved", 1: "resolved"}.get(len(candidates), "ambiguous")
                    references.append({
                        "document": document, "line": number, "reference": ref,
                        "status": status, "candidates": candidates,
                    })

        return {"revision": self.revision, "documents": documents, "references": references}

    def search(
        self, document: str, line: int, terms: list[str], path_prefixes: list[str], limit: int,
    ) -> dict:
        lines = self.document_lines(document)
        if not 1 <= line <= len(lines):
            raise ValueError(f"document line outside 1..{len(lines)}")
        if not 1 <= limit <= 20:
            raise ValueError("limit must be between 1 and 20")
        if not 1 <= len(terms) <= 8 or any(
            not 2 <= len(term.strip()) <= 120 or any(char in term for char in "\r\n\0") for term in terms
        ):
            raise ValueError("provide one to eight single-line literal terms of 2 to 120 characters")
        for prefix in path_prefixes:
            if prefix.startswith("/") or ".." in PurePosixPath(prefix).parts or not prefix.strip("/."):
                raise ValueError("path prefixes must name a repository-relative file or directory")
        terms = list(dict.fromkeys(term.strip().lower() for term in terms))

        # Query each term so common early matches cannot hide a rarer term in the same file.
        matches = defaultdict(dict)
        if path_prefixes:
            pathspecs = [f":(top,literal){posixpath.normpath(prefix)}" for prefix in path_prefixes]
        else:
            pathspecs = [f":(top,glob)**/*.{ext}" for ext in FILE_EXTENSIONS]
        for term in terms:
            output = self._git(
                "grep", "--no-color", "-I", "-i", "-n", "-z", "-m", "8", "-F", "-e", term,
                self.revision, "--", *pathspecs, no_matches_ok=True,
            )
            for match in GREP_LINE.finditer(output):
                file = match[1].decode("utf-8", "surrogateescape").removeprefix(self.revision + ":")
                if file not in self.files or file == document or PurePosixPath(file).suffix not in FILE_SUFFIXES:
                    continue
                number = int(match[2])
                excerpt = match[3].decode(errors="replace").strip()
                _, found_terms = matches[file].setdefault(number, (excerpt[:240], set()))
                found_terms.add(term)

        ranked = {"implementation": [], "tests": []}
        for file, hits in matches.items():
            distinct = set().union(*(found for _, found in hits.values()))
            selected = sorted(hits.items(), key=lambda hit: (-len(hit[1][1]), hit[0]))[:4]
            excerpts = [{"line": number, "text": item[0], "terms": sorted(item[1])} for number, item in selected]
            ranked["tests" if _is_test(file) else "implementation"].append(
                (len(distinct), len(hits), {"path": file, "terms": sorted(distinct), "matches": excerpts}),
            )

        return {
            "revision": self.revision,
            "requirement": {"document": document, "line": line, "text": lines[line - 1][:500]},
            "terms": terms,
            **{
                kind: [item for _, _, item in sorted(items, key=lambda row: (-row[0], -row[1], row[2]["path"]))[:limit]]
                for kind, items in ranked.items()
            },
        }


def _prefetch(search: RevisionSearch, documents: list[str], *, semantic_review=False) -> dict:
    """Find bounded candidates for identifiers explicitly quoted in the documents."""
    search.deadline = time.monotonic() + 8
    candidates = []
    capped = len(documents) > 24
    per_document = 24 if semantic_review else 4
    try:
        # Interleave documents so a long design document cannot take the entire budget.
        queries = []
        for document in documents[:24]:
            unique = set()
            document_queries = []
            lines = search.document_lines(document)
            for number, line in enumerate(lines, 1):
                terms = [
                    term for term in dict.fromkeys(INLINE_CODE.findall(line))
                    if 5 <= len(term) <= 100 and SEARCH_IDENTIFIER.fullmatch(term)
                    and (semantic_review or term.lower() not in unique)
                ][:2]
                if terms:
                    document_queries.append((document, number, terms))
                    unique.update(term.lower() for term in terms)
            # Favor distinct regions so the entire sample isn't drawn from the introduction.
            count = min(per_document, len(document_queries))
            if semantic_review and count < len(document_queries):
                capped = True
            queries.append([document_queries[i * len(document_queries) // count] for i in range(count)])
        for index in range(per_document):
            for rows in queries:
                if index >= len(rows):
                    continue
                if len(candidates) >= 24:
                    return {"status": "limit", "candidates": candidates}
                document, number, terms = rows[index]
                result = search.search(document, number, terms, [], limit=1)
                if semantic_review or result["implementation"] or result["tests"]:
                    candidates.append(result)
    except TimeoutError:
        return {"status": "time_limit", "candidates": candidates}
    finally:
        search.deadline = None
    return {"status": "limit" if capped else "ok", "candidates": candidates}


def prefetch_candidates(search, documents, *, config=None, live=False, decision_file=None, live_cache=None):
    try:
        prefetch = _prefetch(search, documents, semantic_review=config is not None)
    except ValueError:
        prefetch = {"status": "unavailable", "candidates": []}
    if config is not None:
        prefetch["semantic"] = prioritize(search, prefetch["candidates"], config,
                                          live=live, decision_file=decision_file, live_cache=live_cache)
    return prefetch


def write_reference_report(
    repo: Path, revision: str, documents: list[str], path: Path, *, live_config=None, live_cache=None,
) -> tuple[list[tuple[str, str]], dict]:
    search = RevisionSearch(repo, revision)
    references = search.references(documents)
    prefetch = prefetch_candidates(search, documents, config=live_config,
                                   live=live_config is not None, live_cache=live_cache)
    references["prefetched_search"] = prefetch
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
        temporary = Path(stream.name)
        try:
            json.dump(references, stream, indent=2)
            stream.write("\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    # Surface common shorthand directory prefixes without putting the full map
    # in the prompt. Omit prefixes that point at different repository directories.
    aliases = defaultdict(lambda: defaultdict(set))
    for row in references["references"]:
        reference = row["reference"].split("#", 1)[0].rstrip("/")
        if row["status"] != "resolved" or reference.startswith((".", "/")):
            continue
        candidate, = row["candidates"]
        if candidate.endswith("/" + reference) and ("/" in reference or row["reference"].endswith("/")):
            prefix = reference.split("/", 1)[0]
            target = candidate.removesuffix(reference) + prefix
            aliases[prefix][target].add(reference)
    hints = [
        (len(sources), prefix, target)
        for prefix, resolved in aliases.items() if len(resolved) == 1
        for target, sources in resolved.items()
    ]
    return ([(prefix, target) for _, prefix, target in sorted(hints, key=lambda hint: (-hint[0], hint[1]))[:12]],
            prefetch)
